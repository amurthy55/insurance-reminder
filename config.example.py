# ================= CONFIG =================
# Copy this file to config.py and fill in your own values.
# DO NOT commit config.py or any credentials to version control.

PORT = "/dev/serial0"
BAUD = "9600"
MODEL = "gpt-4o"
MAX_SMS_LEN = 160
DEBUG = True

ADMIN_NUMBER = "+91XXXXXXXXXX"
MASTER_TELEGRAM_ID = "YOUR_MASTER_TELEGRAM_ID"

TELE_GROUP_ID = "YOUR_TELEGRAM_GROUP_ID"
TELE_BOT_TOKEN = "YOUR_TELEGRAM_BOT_TOKEN"

GOOGLE_DRIVE_ID = "YOUR_GOOGLE_DRIVE_FOLDER_ID"
GOOGLE_AUTH_MODE = "service_account"
GOOGLE_CREDENTIALS_PATH = "your-service-account.json"

INSURANCE_DRIVE_POLL_SECONDS = 300
INSURANCE_REMINDER_POLL_SECONDS = 3600
INSURANCE_REMINDER_DAYS = [60, 45, 30, 15, 7, 2, 1]

MASTER = "+91XXXXXXXXXX"
MUSE = "+91XXXXXXXXXX"
