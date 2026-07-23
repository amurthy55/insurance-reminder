# Insurance Reminder Bot

A Telegram bot that downloads insurance policy PDFs from Google Drive, extracts key details (policy number, insurer, people covered, sum assured, expiry dates, etc.), writes them to CSV files, and sends renewal reminders to the configured Telegram chat(s) on specified days before expiry.

## Features

- **Google Drive sync**: Polls a Google Drive folder for new or changed insurance policy PDFs.
- **PDF extraction**: Extracts text from PDFs and parses relevant policy fields.
- **CSV export**: Saves each policy as a CSV file with standardized fields.
- **Telegram interface**: Browse policy categories (Term, Family Health, Parents Health, Vehicle) via inline buttons.
- **Renewal reminders**: Sends automated Telegram reminders at configured days before a policy expires.
- **Per-chat setup**: Each Telegram chat can register its own Google Drive folder for personal policies.

## Supported Policy Types

- Term insurance
- Family health insurance (base and top-up)
- Parents health insurance (base and top-up)
- Vehicle insurance (car and bike)

## Requirements

- Python 3.10+
- A Google Cloud project with the Google Drive API enabled
- A Telegram bot token from [@BotFather](https://t.me/botfather)
- A Google Drive folder containing policy PDFs, shared with the service account or OAuth user

## Installation

1. Clone the repository:
   ```bash
   git clone https://github.com/amurthy55/insurance-reminder.git
   cd insurance-reminder
   ```

2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

3. Copy the example configuration and fill in your own values:
   ```bash
   cp config.example.py config.py
   ```

4. Place your Google credentials JSON file in the project root and update `GOOGLE_CREDENTIALS_PATH` in `config.py`.

## Configuration

See `config.example.py` for the required configuration fields. Important fields:

- `TELE_BOT_TOKEN` — your Telegram bot token
- `MASTER_TELEGRAM_ID` — admin Telegram user ID
- `TELE_GROUP_ID` — Telegram group/chat ID where reminders are sent
- `GOOGLE_DRIVE_ID` — default Google Drive folder ID
- `GOOGLE_CREDENTIALS_PATH` — path to your Google service account JSON
- `INSURANCE_REMINDER_DAYS` — list of days before expiry on which to send reminders (default: `[60, 45, 30, 15, 7, 2, 1]`)
- `INSURANCE_REMINDER_POLL_SECONDS` — reminder check interval in seconds (default: `3600`)

## Usage

Run the bot:
```bash
python insurance_bot.py
```

### Telegram commands

- `/start` — start the bot and show the category keyboard
- `/setup <drive-folder-link>` — link a Google Drive folder to the current chat
- `/refresh` — manually refresh PDFs from Google Drive

The bot also polls Google Drive automatically in the background for changes.

## Running as a systemd service

An example systemd service file is provided in `insurance-bot.service`. Update the paths and user inside the file, then:

```bash
sudo cp insurance-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now insurance-bot
```

## Security & Privacy

This repository intentionally excludes sensitive files via `.gitignore`:

- `config.py` (contains tokens, phone numbers, and IDs)
- Google credential JSON files
- Policy PDFs
- Extracted CSV files (contain personal insurance details)
- Log files

**Never commit PDFs, CSVs, `config.py`, or credential files to version control.**

## Project Structure

```
insurance-reminder/
├── insurance_bot.py          # Main bot logic
├── config.example.py         # Example configuration (copy to config.py)
├── requirements.txt          # Python dependencies
├── insurance-bot.service     # Example systemd service file
├── .gitignore                # Excludes sensitive files
└── README.md                 # This file
```

## License

This project is for personal use. Please do not distribute personal insurance data or credentials.
