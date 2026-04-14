"""
Smart Paste — Desktop App
Context-aware clipboard paste with GUI, snippets editor, and log viewer.
"""

from dotenv import load_dotenv
load_dotenv()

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

import customtkinter as ctk
import keyboard
import mss
import pyautogui
import pyperclip
from PIL import Image
from openai import OpenAI

# ── Paths ───────────────────────────────────────────────────────────────────
APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(APP_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "smart_paste.log")
SNIPPETS_FILE = os.path.join(APP_DIR, "snippets.json")
os.makedirs(LOG_DIR, exist_ok=True)

# ── Defaults ────────────────────────────────────────────────────────────────
DEFAULT_HOTKEY = "windows+shift+v"
DEFAULT_MODEL = "gpt-4.1-mini"
MAX_CLIPBOARD_ITEMS = 20

# ── Logging ─────────────────────────────────────────────────────────────────
logger = logging.getLogger("smart_paste")
logger.setLevel(logging.DEBUG)
fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
fh.setLevel(logging.DEBUG)
fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-5s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
logger.addHandler(fh)

client = OpenAI()
run_counter = 0


# ═══════════════════════════════════════════════════════════════════════════
#  CORE ENGINE (same logic as smart_paste.py)
# ═══════════════════════════════════════════════════════════════════════════

def load_snippets() -> dict[str, str]:
    if not os.path.exists(SNIPPETS_FILE):
        return {}
    try:
        with open(SNIPPETS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"Failed to load snippets: {e}")
        return {}


def save_snippets(data: dict[str, str]):
    with open(SNIPPETS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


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
        if result.returncode == 0 and result.stdout.strip():
            items = result.stdout.split(DELIM)
            items = [item.strip() for item in items if item.strip()]
            seen = set()
            unique = []
            for item in items:
                key = item[:200]
                if key not in seen:
                    seen.add(key)
                    unique.append(item)
            return unique[:MAX_CLIPBOARD_ITEMS]
    except Exception as e:
        logger.warning(f"Clipboard history failed: {e}")
    current = pyperclip.paste()
    return [current] if current else []


def get_all_items() -> tuple[list[str], list[str]]:
    items, labels = [], []
    for name, text in load_snippets().items():
        items.append(text)
        labels.append(f"snippet:{name}")
    for text in get_clipboard_history():
        items.append(text)
        labels.append("clipboard")
    return items, labels


def take_screenshot_b64() -> str:
    with mss.mss() as sct:
        shot = sct.grab(sct.monitors[1])
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        img.thumbnail((1280, 720), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=70)
        return base64.b64encode(buf.getvalue()).decode()


def pick_best_item(screenshot_b64: str, items: list[str], labels: list[str], run_id: str, model: str) -> int:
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
        "- Items tagged [snippet:...] are the user's saved personal snippets — prefer these when they fit\n"
        "- Prefer longer, ready-to-use content over short fragments or commands\n"
        "- If composing an email, pick a full email body/draft, not a subject line or instruction\n"
        "- Match recipient context: if the email is to someone@company.com, prefer content mentioning that company\n"
        "- API keys, response IDs, and raw data are almost never what the user wants to paste\n\n"
        f"Here are the available items:\n{numbered}\n\n"
        'Respond in JSON: {"index": <number>, "app": "<app on screen>", "context": "<what user is doing>", "reason": "<why this item fits best>"}\n'
        'If nothing is relevant: {"index": 0, "app": "...", "context": "...", "reason": "none relevant"}'
    )

    logger.debug(f"[{run_id}] GPT request prompt:\n{prompt_text}")

    response = client.chat.completions.create(
        model=model,
        max_tokens=150,
        temperature=0,
        messages=[{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{screenshot_b64}", "detail": "low"}},
                {"type": "text", "text": prompt_text},
            ],
        }],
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
        reason = parsed.get("reason", "")
        logger.info(f"[{run_id}] GPT: index={idx}, app=\"{app}\", context=\"{context}\", reason=\"{reason}\"")
        if idx == 0:
            return -1
        if 1 <= idx <= len(items):
            return idx - 1
    except json.JSONDecodeError:
        match = re.search(r"\d+", answer)
        if match:
            idx = int(match.group()) - 1
            if 0 <= idx < len(items):
                return idx
    return 0


def paste_item(text: str):
    pyperclip.copy(text)
    time.sleep(0.05)
    pyautogui.hotkey("ctrl", "v")


def run_smart_paste(model: str, status_callback=None):
    global run_counter
    run_counter += 1
    run_id = f"run-{run_counter}"

    def update_status(msg):
        logger.info(msg)
        if status_callback:
            status_callback(msg)

    try:
        update_status(f"[{run_id}] Triggered!")
        t_start = time.perf_counter()

        update_status("Taking screenshot...")
        screenshot_b64 = take_screenshot_b64()
        t_screenshot = time.perf_counter()

        screenshot_path = os.path.join(LOG_DIR, f"{run_id}_screenshot.jpg")
        with open(screenshot_path, "wb") as f:
            f.write(base64.b64decode(screenshot_b64))

        update_status("Grabbing snippets + clipboard...")
        items, labels = get_all_items()
        t_clipboard = time.perf_counter()

        n_snip = sum(1 for l in labels if l.startswith("snippet"))
        n_clip = sum(1 for l in labels if l == "clipboard")
        for i, (item, label) in enumerate(zip(items, labels)):
            preview = item[:120].replace("\n", "\\n")
            logger.debug(f"[{run_id}]   [{label}] {i+1}: {preview}")

        if not items:
            update_status("No items found.")
            return
        if len(items) == 1:
            paste_item(items[0])
            t_end = time.perf_counter()
            update_status(f"Pasted only item. Total: {t_end-t_start:.2f}s")
            return

        update_status(f"Asking {model} ({n_snip} snippets + {n_clip} clipboard)...")
        best = pick_best_item(screenshot_b64, items, labels, run_id, model)
        t_gpt = time.perf_counter()

        if best == -1:
            update_status(f"No relevant item. GPT: {t_gpt-t_clipboard:.2f}s")
            return

        chosen = items[best]
        source = labels[best]
        preview = chosen[:60].replace("\n", " ")
        paste_item(chosen)
        t_end = time.perf_counter()

        update_status(f"Pasted #{best+1} [{source}]: \"{preview}...\" | Total: {t_end-t_start:.2f}s")

    except Exception as e:
        update_status(f"Error: {e}")
        logger.error(f"[{run_id}] Error: {e}", exc_info=True)


# ═══════════════════════════════════════════════════════════════════════════
#  GUI APP
# ═══════════════════════════════════════════════════════════════════════════

class SmartPasteApp(ctk.CTk):
    def __init__(self):
        super().__init__()

        self.title("Smart Paste")
        self.geometry("750x600")
        self.minsize(600, 450)

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("green")

        self.hotkey = DEFAULT_HOTKEY
        self.model = DEFAULT_MODEL
        self.is_listening = False

        self._build_ui()
        self._load_snippets()
        self._refresh_log()

    # ── UI Layout ───────────────────────────────────────────────────────

    def _build_ui(self):
        # Top bar
        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=15, pady=(15, 5))

        ctk.CTkLabel(top, text="Smart Paste", font=ctk.CTkFont(size=22, weight="bold")).pack(side="left")

        self.status_label = ctk.CTkLabel(top, text="Stopped", text_color="gray", font=ctk.CTkFont(size=13))
        self.status_label.pack(side="right", padx=10)

        self.toggle_btn = ctk.CTkButton(top, text="Start Listening", command=self._toggle_listening, width=140,
                                         fg_color="#2ea043", hover_color="#238636")
        self.toggle_btn.pack(side="right")

        # Tabs
        self.tabs = ctk.CTkTabview(self)
        self.tabs.pack(fill="both", expand=True, padx=15, pady=10)

        self.tab_snippets = self.tabs.add("Snippets")
        self.tab_logs = self.tabs.add("Logs")
        self.tab_settings = self.tabs.add("Settings")

        self._build_snippets_tab()
        self._build_logs_tab()
        self._build_settings_tab()

        # Bottom status bar
        bottom = ctk.CTkFrame(self, height=30, fg_color=("gray90", "gray17"))
        bottom.pack(fill="x", side="bottom")
        self.bottom_status = ctk.CTkLabel(bottom, text="Ready", font=ctk.CTkFont(size=11), text_color="gray")
        self.bottom_status.pack(side="left", padx=15, pady=4)

    # ── Snippets Tab ────────────────────────────────────────────────────

    def _build_snippets_tab(self):
        toolbar = ctk.CTkFrame(self.tab_snippets, fg_color="transparent")
        toolbar.pack(fill="x", pady=(0, 8))

        ctk.CTkButton(toolbar, text="+ Add Snippet", command=self._add_snippet_row, width=120).pack(side="left")
        ctk.CTkButton(toolbar, text="Save", command=self._save_snippets, width=80,
                       fg_color="#2ea043", hover_color="#238636").pack(side="left", padx=8)
        ctk.CTkButton(toolbar, text="Reload", command=self._load_snippets, width=80,
                       fg_color="gray30", hover_color="gray40").pack(side="left")

        # Scrollable frame for snippet rows
        self.snippets_scroll = ctk.CTkScrollableFrame(self.tab_snippets)
        self.snippets_scroll.pack(fill="both", expand=True)

        self.snippet_rows = []

    def _add_snippet_row(self, name="", value=""):
        row_frame = ctk.CTkFrame(self.snippets_scroll, fg_color="transparent")
        row_frame.pack(fill="x", pady=3)

        name_entry = ctk.CTkEntry(row_frame, placeholder_text="name (e.g. email)", width=140)
        name_entry.pack(side="left", padx=(0, 6))
        if name:
            name_entry.insert(0, name)

        value_entry = ctk.CTkTextbox(row_frame, height=60, wrap="word")
        value_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        if value:
            value_entry.insert("1.0", value)

        del_btn = ctk.CTkButton(row_frame, text="X", width=30, fg_color="red", hover_color="darkred",
                                 command=lambda: self._delete_snippet_row(row_frame))
        del_btn.pack(side="right")

        self.snippet_rows.append((row_frame, name_entry, value_entry))

    def _delete_snippet_row(self, row_frame):
        self.snippet_rows = [(f, n, v) for f, n, v in self.snippet_rows if f != row_frame]
        row_frame.destroy()

    def _load_snippets(self):
        # Clear existing
        for frame, _, _ in self.snippet_rows:
            frame.destroy()
        self.snippet_rows = []

        data = load_snippets()
        for name, value in data.items():
            self._add_snippet_row(name, value)

        if not data:
            self._add_snippet_row()

        self._set_bottom_status(f"Loaded {len(data)} snippets")

    def _save_snippets(self):
        data = {}
        for _, name_entry, value_entry in self.snippet_rows:
            name = name_entry.get().strip()
            value = value_entry.get("1.0", "end-1c").strip()
            if name and value:
                data[name] = value

        save_snippets(data)
        self._set_bottom_status(f"Saved {len(data)} snippets")

    # ── Logs Tab ────────────────────────────────────────────────────────

    def _build_logs_tab(self):
        toolbar = ctk.CTkFrame(self.tab_logs, fg_color="transparent")
        toolbar.pack(fill="x", pady=(0, 8))

        ctk.CTkButton(toolbar, text="Refresh", command=self._refresh_log, width=80).pack(side="left")
        ctk.CTkButton(toolbar, text="Clear Log", command=self._clear_log, width=80,
                       fg_color="gray30", hover_color="gray40").pack(side="left", padx=8)
        ctk.CTkButton(toolbar, text="Open Log File", command=lambda: os.startfile(LOG_FILE), width=110,
                       fg_color="gray30", hover_color="gray40").pack(side="left")
        ctk.CTkButton(toolbar, text="Open Screenshots", command=lambda: os.startfile(LOG_DIR), width=130,
                       fg_color="gray30", hover_color="gray40").pack(side="left", padx=8)

        self.log_textbox = ctk.CTkTextbox(self.tab_logs, font=ctk.CTkFont(family="Consolas", size=12), wrap="word")
        self.log_textbox.pack(fill="both", expand=True)

    def _refresh_log(self):
        self.log_textbox.configure(state="normal")
        self.log_textbox.delete("1.0", "end")
        if os.path.exists(LOG_FILE):
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                # Read last 200 lines
                lines = f.readlines()
                tail = lines[-200:] if len(lines) > 200 else lines
                self.log_textbox.insert("1.0", "".join(tail))
        self.log_textbox.configure(state="disabled")
        self.log_textbox.see("end")
        self._set_bottom_status("Log refreshed")

    def _clear_log(self):
        if os.path.exists(LOG_FILE):
            open(LOG_FILE, "w").close()
        self._refresh_log()
        self._set_bottom_status("Log cleared")

    # ── Settings Tab ────────────────────────────────────────────────────

    def _build_settings_tab(self):
        frame = ctk.CTkFrame(self.tab_settings, fg_color="transparent")
        frame.pack(fill="x", padx=20, pady=20)

        # Hotkey
        ctk.CTkLabel(frame, text="Hotkey", font=ctk.CTkFont(size=14, weight="bold")).grid(row=0, column=0, sticky="w", pady=(0, 4))
        self.hotkey_entry = ctk.CTkEntry(frame, width=250)
        self.hotkey_entry.insert(0, self.hotkey)
        self.hotkey_entry.grid(row=0, column=1, padx=15, pady=(0, 4))

        # Model
        ctk.CTkLabel(frame, text="Model", font=ctk.CTkFont(size=14, weight="bold")).grid(row=1, column=0, sticky="w", pady=8)
        self.model_menu = ctk.CTkOptionMenu(frame, values=["gpt-4.1-nano", "gpt-4.1-mini", "gpt-4.1", "gpt-4o-mini", "gpt-4o"],
                                             width=250)
        self.model_menu.set(self.model)
        self.model_menu.grid(row=1, column=1, padx=15, pady=8)

        # Apply
        ctk.CTkButton(frame, text="Apply Settings", command=self._apply_settings, width=140,
                       fg_color="#2ea043", hover_color="#238636").grid(row=2, column=1, padx=15, pady=15, sticky="w")

        # Info
        info_frame = ctk.CTkFrame(self.tab_settings, fg_color=("gray85", "gray20"), corner_radius=8)
        info_frame.pack(fill="x", padx=20, pady=(10, 0))
        info_text = (
            f"App directory: {APP_DIR}\n"
            f"Snippets file: {SNIPPETS_FILE}\n"
            f"Log directory: {LOG_DIR}"
        )
        ctk.CTkLabel(info_frame, text=info_text, font=ctk.CTkFont(family="Consolas", size=11),
                      justify="left").pack(padx=15, pady=10, anchor="w")

    def _apply_settings(self):
        new_hotkey = self.hotkey_entry.get().strip()
        new_model = self.model_menu.get()

        if self.is_listening and new_hotkey != self.hotkey:
            # Re-register hotkey
            keyboard.remove_all_hotkeys()
            self.hotkey = new_hotkey
            keyboard.add_hotkey(self.hotkey, self._trigger_paste)
            self._set_bottom_status(f"Hotkey changed to {self.hotkey}")

        self.hotkey = new_hotkey
        self.model = new_model
        self._set_bottom_status(f"Settings applied: {self.model}, {self.hotkey}")

    # ── Listening toggle ────────────────────────────────────────────────

    def _toggle_listening(self):
        if self.is_listening:
            keyboard.remove_all_hotkeys()
            self.is_listening = False
            self.toggle_btn.configure(text="Start Listening", fg_color="#2ea043", hover_color="#238636")
            self.status_label.configure(text="Stopped", text_color="gray")
            self._set_bottom_status("Stopped listening")
        else:
            keyboard.add_hotkey(self.hotkey, self._trigger_paste)
            self.is_listening = True
            self.toggle_btn.configure(text="Stop Listening", fg_color="#da3633", hover_color="#b62324")
            self.status_label.configure(text=f"Listening: {self.hotkey}", text_color="#2ea043")
            self._set_bottom_status(f"Listening for {self.hotkey}")

    def _trigger_paste(self):
        threading.Thread(target=run_smart_paste, args=(self.model, self._set_bottom_status), daemon=True).start()
        # Auto-refresh log after a delay
        self.after(4000, self._refresh_log)

    # ── Status bar ──────────────────────────────────────────────────────

    def _set_bottom_status(self, msg: str):
        try:
            self.bottom_status.configure(text=msg)
        except Exception:
            pass  # GUI might not be ready yet


# ═══════════════════════════════════════════════════════════════════════════
#  ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    app = SmartPasteApp()
    app.mainloop()
