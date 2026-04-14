# Smart Paste

**AI-powered context-aware clipboard paste for Windows**

Press `Win+Shift+V` and Smart Paste takes a screenshot, reads your clipboard history and saved snippets, asks GPT what you're doing on screen, and automatically pastes the most relevant content — no menu, no searching, no thinking.

---

## Demo

> _Screenshot / GIF placeholder — add a recording of Smart Paste in action here._

---

## Features

- **Hotkey trigger** — `Win+Shift+V` fires the whole pipeline instantly
- **Clipboard history** — reads up to 20 recent clipboard items via the Windows UWP API
- **Personal snippets** — save reusable text (email templates, pitches, bios) in `snippets.json`
- **GPT vision** — sends a screenshot to GPT-4.1-mini to understand context before choosing what to paste
- **GUI app** — `smart_paste_app.py` provides a full desktop UI with snippets editor, log viewer, and settings
- **System tray mode** — runs silently in the background with a tray icon and right-click menu
- **Auto-start** — `--install` adds Smart Paste to Windows Startup via a VBS wrapper
- **Structured logging** — every run is logged to `logs/smart_paste.log` with timing, GPT reasoning, and a saved screenshot

---

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/your-username/smart-paste.git
cd smart-paste
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Set your OpenAI API key

Create a `.env` file in the project root:

```
OPENAI_API_KEY=sk-...your-key-here...
```

### 4. Enable Windows clipboard history

Smart Paste reads from the Windows clipboard history. Make sure it is turned on:

> **Settings → System → Clipboard → Clipboard history → On**

### 5. (Optional) Create your snippets

Copy the example snippets file and fill in your own content:

```bash
cp snippets.example.json snippets.json
```

Then edit `snippets.json` with your own email templates, pitches, bios, etc. You can also manage snippets from the GUI.

---

## Usage

### GUI app (recommended)

```bash
python smart_paste_app.py
```

Opens a desktop window with:
- **Snippets tab** — add, edit, and delete saved snippets
- **Logs tab** — view recent log output and open saved screenshots
- **Settings tab** — change the hotkey and GPT model on the fly

Click **Start Listening**, then press `Win+Shift+V` anywhere on your PC.

### CLI / headless

```bash
python smart_paste.py
```

Prints status to the console. Press `Ctrl+C` to quit.

#### System tray mode

```bash
python smart_paste.py --tray
```

Hides the console window and shows a tray icon. Right-click the icon to edit snippets, view the log, or quit.

#### Auto-start on login

```bash
# Install (adds to Windows Startup)
python smart_paste.py --install

# Remove
python smart_paste.py --uninstall
```

---

## Snippets

Snippets are key-value pairs stored in `snippets.json`. They are always included in the list of items shown to GPT, labelled with their name so GPT can prefer them when they fit the context.

**Example `snippets.json`:**

```json
{
  "email": "yourname@example.com",
  "phone": "+1-555-000-0000",
  "pitch_email": "Hi [Name],\n\nI wanted to reach out about...",
  "intro": "Hey! I'm [Name], founder of [Company]..."
}
```

A ready-to-use example file is included at `snippets.example.json`.

Snippets are loaded fresh on every hotkey press, so you can edit the file (or use the GUI editor) without restarting the app.

---

## How It Works

```
Win+Shift+V pressed
        │
        ▼
┌───────────────────┐
│  Take screenshot  │  mss captures the primary monitor, resized to 1280×720 JPEG
└────────┬──────────┘
         │
         ▼
┌───────────────────────────────┐
│  Collect candidate items      │
│  • snippets from snippets.json│  loaded from disk (key → text)
│  • clipboard history (≤20)    │  fetched via PowerShell / Windows UWP API
└────────┬──────────────────────┘
         │
         ▼
┌──────────────────────────────────────────────────────┐
│  GPT vision call (gpt-4.1-mini, detail: low)         │
│  Prompt: screenshot + numbered list of items         │
│  Response: JSON { index, app, context, reason }      │
└────────┬─────────────────────────────────────────────┘
         │
         ▼
┌───────────────────────────────┐
│  Paste chosen item            │  pyperclip.copy() + Ctrl+V via pyautogui
└───────────────────────────────┘
         │
         ▼
┌───────────────────────────────┐
│  Log run to logs/             │  screenshot JPEG + structured log entry
└───────────────────────────────┘
```

If GPT returns `index: 0` it means nothing was relevant — no paste is performed.

---

## Configuration

| Setting | Default | Where to change |
|---|---|---|
| Hotkey | `windows+shift+v` | Settings tab in GUI, or edit `HOTKEY` in `smart_paste.py` |
| GPT model | `gpt-4.1-mini` | Settings tab in GUI, or edit `MODEL` in `smart_paste.py` |
| Max clipboard items | `20` | Edit `MAX_CLIPBOARD_ITEMS` in either source file |
| Snippets file | `snippets.json` (next to script) | Edit path `SNIPPETS_FILE` in source |
| Log directory | `logs/` (next to script) | Edit path `LOG_DIR` in source |

Available models (configurable in the GUI):
- `gpt-4.1-nano` — fastest, cheapest
- `gpt-4.1-mini` — default, good balance
- `gpt-4.1` — most accurate
- `gpt-4o-mini` / `gpt-4o` — alternative family

---

## Building a Standalone .exe

You can package Smart Paste into a single executable using PyInstaller so it runs without a Python installation.

```bash
pip install pyinstaller

# GUI app
pyinstaller --onefile --windowed --name SmartPaste smart_paste_app.py

# CLI / tray version
pyinstaller --onefile --name SmartPasteCLI smart_paste.py
```

The output `.exe` will be in the `dist/` folder. Copy `snippets.json` and `.env` next to the executable before running.

> **Note:** The `dist/`, `build/`, and `*.spec` files are excluded from version control via `.gitignore`.

---

## Project Structure

```
smart-paste/
├── smart_paste_app.py      # GUI desktop app (customtkinter)
├── smart_paste.py          # CLI / tray / headless entry point
├── snippets.json           # Your personal snippets (not committed)
├── snippets.example.json   # Example snippets with placeholder values
├── .env                    # Your OpenAI API key (not committed)
├── requirements.txt        # Python dependencies
├── logs/                   # Auto-created; log file + per-run screenshots
└── README.md
```

---

## Requirements

- Windows 10 / 11 (clipboard history API is Windows-only)
- Python 3.10+
- An OpenAI API key with access to a GPT-4 vision model

---

## License

MIT License — see [LICENSE](LICENSE) for details.
