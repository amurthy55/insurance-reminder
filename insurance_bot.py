"""
Insurance Policy Bot

Downloads policy PDFs from Google Drive, extracts important insurance fields with
PyMuPDF, writes matching CSV files, and displays the CSV data through Telegram.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import html
import io
import json
import logging
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib import parse, request

import config

# Setup logging
LOG_DIR = Path("logs")
LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = LOG_DIR / f"insurance_bot_{datetime.now().strftime('%Y%m%d')}.log"
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Clean up old log files (older than 30 days)
def cleanup_old_logs() -> None:
    """Delete log files older than 30 days."""
    try:
        cutoff_date = datetime.now() - timedelta(days=30)
        for log_file in LOG_DIR.glob("insurance_bot_*.log"):
            if log_file.stat().st_mtime < cutoff_date.timestamp():
                log_file.unlink()
                logger.info(f"Deleted old log file: {log_file.name}")
    except Exception as exc:
        logger.error(f"Failed to clean up old logs: {exc}")

cleanup_old_logs()

try:
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

    HAS_GOOGLE_API = True
except ImportError:
    HAS_GOOGLE_API = False

try:
    from google.oauth2.credentials import Credentials as UserCredentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    HAS_GOOGLE_OAUTH = True
except ImportError:
    HAS_GOOGLE_OAUTH = False

try:
    import fitz  # PyMuPDF

    HAS_PYMUPDF = True
except ImportError:
    HAS_PYMUPDF = False

try:
    from pypdf import PdfReader

    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

    HAS_TELEGRAM = True
    TELEGRAM_IMPORT_ERROR = ""
except ImportError:
    HAS_TELEGRAM = False
    TELEGRAM_IMPORT_ERROR = "python-telegram-bot is not installed"


DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
PDF_MIME = "application/pdf"
CSV_MIME = "text/csv"
FIELDS = [
    "policy_name",
    "source_pdf",
    "category",
    "policy_kind",
    "coverage_type",
    "policy_number",
    "group_policy_number",
    "certificate_number",
    "sum_assured",
    "people_assured",
    "policy_start_date",
    "policy_end_date",
    "insurer_name",
    "contact_details",
    "insurer_contact",
    "insurer_email",
    "insurer_website",
    "vehicle_reg_no",
    "vehicle_make_model",
    "vehicle_fuel_type",
    "vehicle_idv",
    "vehicle_year",
    "chassis_engine_no",
]
BUTTONS = [
    ("TERM", "TERM"),
    ("FAMILY_HEALTH", "FAMILY_HEALTH"),
    ("PARENTS_HEALTH", "PARENTS_HEALTH"),
    ("VEHICLE", "VEHICLE"),
    ("REFRESH", "REFRESH"),
]


def _cfg(name: str, default: Any = None) -> Any:
    return getattr(config, name, default)


def _drive_literal(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _csv_path(name: str) -> Path:
    return Path(tempfile.gettempdir()) / name


def _safe_path_name(value: Any, fallback: str = "default") -> str:
    text = str(value or fallback).strip()
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("._-")
    return safe or fallback


@dataclass(frozen=True)
class DriveFile:
    id: str
    name: str
    mime_type: str = ""
    modified_time: str = ""


@dataclass
class UserProfile:
    chat_id: str
    drive_folder_id: str
    local_folder: str
    drive_link: str = ""
    chat_title: str = ""
    created_at: str = ""
    updated_at: str = ""


class DriveManager:
    """Small wrapper around the Drive API with shared-drive support enabled."""

    def __init__(self, credentials_path: str, auth_mode: str = "service_account", token_path: str = "google_token.json"):
        if not HAS_GOOGLE_API:
            raise RuntimeError("Google Drive dependencies are required. Install with: pip install -r requirements.txt")
        self.credentials_path = credentials_path
        self.auth_mode = auth_mode
        self.token_path = Path(token_path)
        creds = self._load_credentials()
        self.service = build("drive", "v3", credentials=creds, cache_discovery=False)

    def _load_credentials(self):
        if self.auth_mode == "oauth":
            if not HAS_GOOGLE_OAUTH:
                raise RuntimeError("OAuth dependencies are required. Install with: pip install -r requirements.txt")
            creds = None
            if self.token_path.exists():
                creds = UserCredentials.from_authorized_user_file(str(self.token_path), DRIVE_SCOPES)
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            if not creds or not creds.valid:
                flow = InstalledAppFlow.from_client_secrets_file(self.credentials_path, DRIVE_SCOPES)
                creds = flow.run_local_server(port=0)
            self.token_path.write_text(creds.to_json(), encoding="utf-8")
            return creds

        return Credentials.from_service_account_file(self.credentials_path, scopes=DRIVE_SCOPES)

    def list_files(self, folder_id: str, mime_type: str | None = None) -> list[DriveFile]:
        clauses = [f"'{_drive_literal(folder_id)}' in parents", "trashed=false"]
        if mime_type:
            clauses.append(f"mimeType='{_drive_literal(mime_type)}'")
        result = (
            self.service.files()
            .list(
                q=" and ".join(clauses),
                fields="files(id,name,mimeType,modifiedTime)",
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
            )
            .execute()
        )
        return [
            DriveFile(
                id=item["id"],
                name=item["name"],
                mime_type=item.get("mimeType", ""),
                modified_time=item.get("modifiedTime", ""),
            )
            for item in result.get("files", [])
        ]

    def list_pdfs(self, folder_id: str) -> list[DriveFile]:
        return [file for file in self.list_files(folder_id, PDF_MIME) if file.name.lower().endswith(".pdf")]

    def list_csvs(self, folder_id: str) -> list[DriveFile]:
        return [file for file in self.list_files(folder_id, CSV_MIME) if file.name.lower().endswith(".csv")]

    def find_file_by_name(self, folder_id: str, name: str) -> DriveFile | None:
        result = (
            self.service.files()
            .list(
                q=(
                    f"'{_drive_literal(folder_id)}' in parents and "
                    f"name='{_drive_literal(name)}' and trashed=false"
                ),
                fields="files(id,name,mimeType,modifiedTime)",
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
            )
            .execute()
        )
        files = result.get("files", [])
        if not files:
            return None
        item = files[0]
        return DriveFile(item["id"], item["name"], item.get("mimeType", ""), item.get("modifiedTime", ""))

    def download_file(self, file_id: str) -> bytes:
        request = self.service.files().get_media(fileId=file_id, supportsAllDrives=True)
        handle = io.BytesIO()
        downloader = MediaIoBaseDownload(handle, request)
        done = False
        while not done:
            _status, done = downloader.next_chunk()
        return handle.getvalue()

    def upload_or_replace_csv(self, folder_id: str, file_path: Path, name: str) -> DriveFile:
        existing = self.find_file_by_name(folder_id, name)
        media = MediaFileUpload(str(file_path), mimetype=CSV_MIME, resumable=False)
        if existing:
            item = (
                self.service.files()
                .update(fileId=existing.id, media_body=media, fields="id,name,mimeType,modifiedTime", supportsAllDrives=True)
                .execute()
            )
        else:
            try:
                item = (
                    self.service.files()
                    .create(
                        body={"name": name, "parents": [folder_id]},
                        media_body=media,
                        fields="id,name,mimeType,modifiedTime",
                        supportsAllDrives=True,
                    )
                    .execute()
                )
            except Exception as exc:
                if "Service Accounts do not have storage quota" in str(exc):
                    raise RuntimeError(
                        "Google rejected CSV creation because service accounts cannot own new files in a normal "
                        "My Drive folder. Use a real Google Workspace Shared Drive, pre-create the CSV files so "
                        "the bot can update them, or switch GOOGLE_AUTH_MODE to 'oauth' with an OAuth client JSON."
                    ) from exc
                raise
        return DriveFile(item["id"], item["name"], item.get("mimeType", ""), item.get("modifiedTime", ""))


class InsuranceExtractor:
    """Extracts a compact insurance-policy summary from embedded PDF text."""

    def __init__(self) -> None:
        if not HAS_PYMUPDF and not HAS_PYPDF:
            raise RuntimeError("PDF extraction requires either pypdf or PyMuPDF. Install with: pip install -r requirements.txt")

    def extract_from_pdf(self, pdf_bytes: bytes, filename: str = "") -> dict[str, str]:
        text = self.extract_text(pdf_bytes)
        data = self.extract_from_text(text)
        data.update(self.infer_from_filename(filename))
        data["source_pdf"] = filename
        data["policy_name"] = Path(filename).stem if filename else data.get("policy_name", "")
        return {field: data.get(field, "") for field in FIELDS}

    @staticmethod
    def extract_text(pdf_bytes: bytes, max_pages: int = 8) -> str:
        if HAS_PYMUPDF:
            with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
                return "\n".join(doc[page_num].get_text("text") for page_num in range(min(len(doc), max_pages)))
        reader = PdfReader(io.BytesIO(pdf_bytes))
        pages = reader.pages[:max_pages]
        return "\n".join((page.extract_text() or "") for page in pages)

    def extract_from_text(self, text: str) -> dict[str, str]:
        normalized = self._normalize_text(text)
        data: dict[str, str] = {}
        data["group_policy_number"] = self._label_value(normalized, ["Group Policy No.", "Group Policy No", "Master Policy No"])
        data["certificate_number"] = self._label_value(
            normalized,
            ["Certificate of Insurance No", "Certificate No.", "Certificate No", "Certificate Number"],
        )
        account_number = self._label_value(normalized, ["Account Number"])
        if not data["certificate_number"] or data["certificate_number"] == data["group_policy_number"]:
            data["certificate_number"] = account_number or data["certificate_number"]
        labelled_policy = self._label_value(normalized, ["Policy No.", "Policy No", "Policy Number", "Policy ID"])
        data["policy_number"] = self._best_policy_number(
            labelled_policy,
            data["certificate_number"],
            data["group_policy_number"],
            normalized,
        ) or self._first_match(
            normalized,
            [
                r"\bPolicy\s*(?:No\.?|Number|ID)\s*[:\-]?\s*([A-Z0-9][A-Z0-9\/\-]{4,})",
                r"\bCertificate\s*(?:of\s*Insurance\s*)?(?:No\.?|Number)\s*[:\-]?\s*([A-Z0-9][A-Z0-9\/\-]{4,})",
            ],
        )
        data["sum_assured"] = self._extract_sum_assured(normalized)
        start, end = self._extract_policy_period(normalized)
        data["policy_start_date"] = start
        data["policy_end_date"] = end
        data["insurer_name"] = self._extract_insurer_name(normalized)
        contacts = self._extract_contacts(normalized)
        data.update(contacts)
        data["people_assured"] = "; ".join(self._extract_people(normalized))
        # Vehicle-specific fields
        data["vehicle_reg_no"] = self._extract_vehicle_reg_no(normalized)
        data["vehicle_make_model"] = self._extract_vehicle_make_model(normalized)
        data["vehicle_fuel_type"] = self._extract_vehicle_fuel_type(normalized)
        data["vehicle_idv"] = self._extract_vehicle_idv(normalized)
        data["vehicle_year"] = self._extract_vehicle_year(normalized)
        data["chassis_engine_no"] = self._extract_chassis_engine_no(normalized)
        if not data["sum_assured"] and data["vehicle_idv"]:
            data["sum_assured"] = data["vehicle_idv"]
        # Override people_assured with vehicle owner for vehicle policies
        if data["vehicle_reg_no"] or data["vehicle_make_model"]:
            vehicle_owner = self._extract_vehicle_owner(normalized)
            if vehicle_owner:
                data["people_assured"] = vehicle_owner
        return data

    @staticmethod
    def infer_from_filename(filename: str) -> dict[str, str]:
        stem = Path(filename).stem.upper()
        data = {"category": "", "policy_kind": "", "coverage_type": ""}
        if "TERM" in stem:
            data["category"] = "TERM"
            data["policy_kind"] = "TERM"
        elif "FAMILY" in stem:
            data["category"] = "FAMILY_HEALTH"
            data["policy_kind"] = "HEALTH"
        elif "PARENTS" in stem or "PARENT" in stem:
            data["category"] = "PARENTS_HEALTH"
            data["policy_kind"] = "HEALTH"
        elif "VEHICLE" in stem or "CAR" in stem or "BIKE" in stem or "TWO WHEELER" in stem or "FOUR WHEELER" in stem:
            data["category"] = "VEHICLE"
            data["policy_kind"] = "VEHICLE"
        if "TOPUP" in stem or "TOP-UP" in stem:
            data["coverage_type"] = "TOPUP"
        elif "BASE" in stem:
            data["coverage_type"] = "BASE"
        elif "COMPREHENSIVE" in stem:
            data["coverage_type"] = "COMPREHENSIVE"
        elif "THIRD PARTY" in stem or "TP" in stem:
            data["coverage_type"] = "THIRD_PARTY"
        return data

    @staticmethod
    def _normalize_text(text: str) -> str:
        text = text.replace("\u20b9", "₹")
        text = re.sub(r"[ \t]+", " ", text)
        return re.sub(r"\n{2,}", "\n", text)

    @staticmethod
    def _first_match(text: str, patterns: list[str], group: int = 1) -> str:
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                if group == -1:
                    return next((g for g in reversed(match.groups()) if g), "").strip()
                return match.group(group).strip()
        return ""

    @staticmethod
    def _label_value(text: str, labels: list[str]) -> str:
        lines = [line.strip() for line in text.splitlines()]
        label_words = {
            "certificate no",
            "master policy no",
            "policy no",
            "group policy no",
            "account number",
            "certificate number",
        }
        for index, line in enumerate(lines):
            compact_line = line.rstrip(":").strip().lower()
            for label in labels:
                compact_label = label.rstrip(":").strip().lower()
                if compact_line == compact_label and index + 1 < len(lines):
                    for nearby in lines[index + 1 : index + 8]:
                        candidate = nearby.strip(" :-")
                        if not candidate or candidate.lower().rstrip(".") in label_words:
                            continue
                        if re.search(r"[A-Z0-9]/[A-Z0-9]|[A-Z]\d|\d{5,}", candidate, re.IGNORECASE):
                            return candidate
                    return ""
                match = re.match(rf"^{re.escape(label)}\s*[:\-]?\s*(.+)$", line, re.IGNORECASE)
                if match:
                    candidate = match.group(1).strip(" :-")
                    if candidate.lower().rstrip(".") not in label_words:
                        return candidate
        return ""

    @staticmethod
    def _best_policy_number(*values: str) -> str:
        text = values[-1] if values else ""
        candidates = [value.strip() for value in values[:-1] if value and value.strip()]
        for value in re.findall(r"\b[A-Z]/[0-9A-Z]+/[0-9A-Z]+/[0-9A-Z]+/[0-9A-Z]+\b", text, re.IGNORECASE):
            candidates.append(value)
        blocked = ("IRDAI", "REGN", "CIN", "UIN", "UNIQUE")
        usable = [value for value in candidates if not any(word in value.upper() for word in blocked)]
        if not usable:
            return ""
        cert_like = [value for value in usable if re.match(r"^[A-Z]/", value, re.IGNORECASE)]
        return cert_like[0] if cert_like else usable[0]

    def _extract_sum_assured(self, text: str) -> str:
        candidates: list[tuple[float, str]] = []
        label_patterns = [
            r"Sum\s*(?:Insured|Assured)",
            r"(?:Coverage|Insured)\s*Amount",
        ]
        money_pattern = r"(?:Rs\.?|INR|₹|`)?\s*([0-9][0-9,]*(?:\.\d{1,2})?\s*(?:Lac|Lakh|Cr|Crore)?)"
        for label in label_patterns:
            for match in re.finditer(rf"\b{label}\b", text, re.IGNORECASE):
                window = text[match.end() : match.end() + 180]
                label_window = text[match.start() : match.start() + 40].lower()
                if "basis" in label_window:
                    continue
                if re.match(r"\s*(?:as|is|will|shall|pay|payable)\b", window, re.IGNORECASE):
                    continue
                for value_match in re.finditer(money_pattern, window, re.IGNORECASE):
                    before = window[max(0, value_match.start() - 8) : value_match.start()]
                    after = window[value_match.end() : value_match.end() + 3]
                    if "%" in before or "%" in after:
                        continue
                    raw = value_match.group(1)
                    numeric = self._money_to_number(raw)
                    if 1000 <= numeric <= 100000000:
                        candidates.append((numeric, self._normalize_money(raw)))
                    break

        lines = [line.strip() for line in text.splitlines()]
        for index, line in enumerate(lines):
            if re.search(r"Sum\s+Insured|Sum\s+Assured", line, re.IGNORECASE):
                if re.search(r"basis|limit per|bonus|health check", line, re.IGNORECASE):
                    continue
                nearby_lines = [line] + lines[index + 1 : index + 5]
                for nearby in nearby_lines:
                    if re.search(r"\b(?:will|shall)\s+pay\b|%|id card|account|basis", nearby, re.IGNORECASE):
                        continue
                    value = re.search(r"\b([0-9][0-9,]*(?:\.\d{1,2})?\s*(?:Lac|Lakh|Cr|Crore)?)\b", nearby, re.IGNORECASE)
                    if value:
                        raw = value.group(1)
                        numeric = self._money_to_number(raw)
                        if 1000 <= numeric <= 100000000:
                            candidates.append((numeric, self._normalize_money(raw)))
                            break
        if not candidates:
            return ""
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    @staticmethod
    def _normalize_money(value: str) -> str:
        value = re.sub(r"\s+", " ", value.replace(",", "")).strip()
        match = re.fullmatch(r"([0-9]+(?:\.\d+)?)\s*(Lac|Lakh|Cr|Crore)", value, re.IGNORECASE)
        if not match:
            return value
        amount = float(match.group(1))
        unit = match.group(2).lower()
        multiplier = 10000000 if unit in {"cr", "crore"} else 100000
        normalized = int(amount * multiplier)
        return str(normalized)

    @staticmethod
    def _money_to_number(value: str) -> float:
        value = re.sub(r"\s+", " ", value.replace(",", "")).strip()
        match = re.fullmatch(r"([0-9]+(?:\.\d+)?)\s*(Lac|Lakh|Cr|Crore)", value, re.IGNORECASE)
        if match:
            multiplier = 10000000 if match.group(2).lower() in {"cr", "crore"} else 100000
            return float(match.group(1)) * multiplier
        try:
            return float(value)
        except ValueError:
            return 0.0

    def _extract_policy_period(self, text: str) -> tuple[str, str]:
        numeric_date = r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
        month_date = r"\d{1,2}[-/ ](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*[-/ ]\d{2,4}"
        date = rf"(?:{numeric_date}|{month_date})"
        range_patterns = [
            rf"\b(?:Policy\s*)?Period\s*[:\-]?\s*(?:From)?\s*({date}).{{0,40}}\b(?:To|Till|Until)\s*({date})",
            rf"\bPeriod\s+of\s+Insurance\s*(?:From)?\s*[:\-]?\s*({date}).{{0,60}}\bTo\s*[:\-]?\s*({date})",
            rf"\bFrom\s*({date}).{{0,40}}\bTo\s*({date})",
            rf"\b({date})\s*to\s*({date})",
        ]
        for pattern in range_patterns:
            match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
            if match:
                return self._clean_date(match.group(1)), self._clean_date(match.group(2))
        start = self._date_after_label(
            text,
            [
                "Policy Period - Start Date",
                "Policy Start Date",
                "Start Date",
                "Date of Commencement of Risk",
                "Policy Commencement Date",
                "Date of Inception of Policy",
            ],
        )
        end = self._date_after_label(
            text,
            [
                "Policy Period - End Date",
                "Policy End Date",
                "End Date",
                "Expiry Date",
                "Maturity Date",
                "Date of Maturity",
                "Risk End Date",
                "Policy Expiry Date",
            ],
        )
        if not start:
            start = self._first_match(
                text,
                [
                    rf"\b(?:Start|Commencement|Inception|Effective)\s*(?:Date)?\s*[:\-]?\s*({date})",
                    rf"\bPolicy\s*Start\s*Date\s*[:\-]?\s*({date})",
                ],
            )
        if not end:
            end = self._first_match(
                text,
                [
                    rf"\b(?:End|Expiry|Expiration|Maturity)\s*(?:Date)?\s*[:\-]?\s*({date})",
                    rf"\bValid\s*(?:Till|Until|upto)\s*[:\-]?\s*({date})",
                ],
            )
        if not end and start:
            end = self._infer_end_date_from_term(text, start)
        return self._clean_date(start), self._clean_date(end)

    @staticmethod
    def _clean_date(value: str) -> str:
        return value.replace("-", "/").strip()

    @staticmethod
    def _date_after_label(text: str, labels: list[str]) -> str:
        date = r"(?:\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}[-/ ](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*[-/ ]\d{2,4})"
        lines = [line.strip() for line in text.splitlines()]
        for index, line in enumerate(lines):
            if any(line.rstrip(":").strip().lower() == label.lower() for label in labels):
                for nearby in lines[index + 1 : index + 4]:
                    match = re.search(date, nearby, re.IGNORECASE)
                    if match:
                        return match.group(0)
            for label in labels:
                match = re.search(rf"{re.escape(label)}\s*[:\-]?\s*(?:[A-Za-z ]+)?({date})", line, re.IGNORECASE)
                if match:
                    return match.group(1)
        return ""

    @staticmethod
    def _infer_end_date_from_term(text: str, start: str) -> str:
        years = InsuranceExtractor._extract_policy_term_years(text)
        if not years:
            return ""
        start_date = InsuranceExtractor._parse_date(start)
        if not start_date:
            return ""
        try:
            end_date = start_date.replace(year=start_date.year + years)
        except ValueError:
            end_date = start_date.replace(month=2, day=28, year=start_date.year + years)
        return end_date.strftime("%d/%b/%Y")

    @staticmethod
    def _extract_policy_term_years(text: str) -> int | None:
        lines = [line.strip() for line in text.splitlines()]
        for index, line in enumerate(lines):
            if not re.search(r"\bPolicy\s+Term\b", line, re.IGNORECASE):
                continue
            same_line = re.search(r"\b(\d{1,2})\s*(?:years|yrs|year)\b", line, re.IGNORECASE)
            if same_line:
                return int(same_line.group(1))
            for nearby in lines[index + 1 : index + 8]:
                match = re.fullmatch(r"(\d{1,2})\s*(?:years|yrs|year)?", nearby, re.IGNORECASE)
                if match:
                    return int(match.group(1))
        match = re.search(r"\bPolicy\s+Term\s*[:\-]\s*(\d{1,2})\s*(?:years|yrs|year)\b", text, re.IGNORECASE)
        return int(match.group(1)) if match else None

    @staticmethod
    def _parse_date(value: str) -> datetime | None:
        normalized = value.replace("-", "/").replace(" ", "/").strip()
        for fmt in ("%d/%m/%Y", "%d/%m/%y", "%d/%b/%Y", "%d/%B/%Y", "%d/%b/%y", "%d/%B/%y"):
            try:
                return datetime.strptime(normalized, fmt)
            except ValueError:
                continue
        return None

    @staticmethod
    def _extract_insurer_name(text: str) -> str:
        for_match = re.search(
            r"\bFor\s+([A-Z][A-Za-z &.'-]*(?:Insurance|Assurance)[A-Za-z &.'-]*(?:Co\.?|Company)?[,.\s]*(?:Ltd\.?|Limited))",
            text,
        )
        if for_match:
            return re.sub(r"\s+", " ", for_match.group(1)).strip(" ,.")
        company_match = re.search(
            r"\b([A-Z][A-Za-z &.'-]*(?:Life|Health|General)\s+Insurance\s+Company\s+Limited)\b",
            text,
        )
        if company_match:
            return company_match.group(1).strip()
        health_match = re.search(r"\b([A-Z][A-Za-z &.'-]*Health Insurance Limited)\b", text)
        if health_match:
            return health_match.group(1).strip()
        patterns = [
            r"\bInsurer\s*[:\-]?\s*([A-Z][A-Za-z0-9 &.,'-]{3,80})",
            r"\bInsurance\s*(?:Company|Provider)\s*[:\-]?\s*([A-Z][A-Za-z0-9 &.,'-]{3,80})",
            r"\bIssued\s*by\s*[:\-]?\s*([A-Z][A-Za-z0-9 &.,'-]{3,80})",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                value = re.split(r"\n|Policy|Address|Customer", match.group(1))[0]
                cleaned = value.strip(" :-,")
                if not re.search(r"\b(?:continuous|period|covered|waiting)\b", cleaned, re.IGNORECASE):
                    return cleaned
        company_line = re.search(r"^([A-Z][A-Za-z &.'-]*(?:Insurance|Life|General|Health)[A-Za-z &.'-]*(?:Limited|Ltd)?)$", text, re.MULTILINE)
        return company_line.group(1).strip() if company_line else ""

    @staticmethod
    def _extract_contacts(text: str) -> dict[str, str]:
        emails = InsuranceExtractor._ranked_contacts(
            text,
            r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
            normalizer=lambda value: value.strip().rstrip(".,)").lower(),
            minimum_positive_score=1,
        )
        websites = []
        for website in re.findall(r"\b(?:https?://)?(?:www\.)[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?:/[^\s]*)?", text):
            cleaned = website.rstrip(".,)")
            if cleaned not in websites:
                websites.append(cleaned)
        phone_pattern = (
            r"(?<!\d)(?:\+?91[-\s]?)?(?:[6-9]\d{9}|"
            r"1(?:800|860)[-\s]?\d{3}[-\s]?\d{3,4}|"
            r"0\d{2,5}[-\s]?\d{6,8})(?!\d)"
        )
        phones = InsuranceExtractor._ranked_contacts(
            text,
            phone_pattern,
            normalizer=InsuranceExtractor._normalize_phone,
            minimum_positive_score=2,
        )
        details = []
        if phones:
            details.append("Phone: " + ", ".join(phones[:3]))
        if emails:
            details.append("Email: " + ", ".join(emails[:2]))
        if websites:
            details.append("Website: " + ", ".join(websites[:2]))
        return {
            "insurer_contact": ", ".join(phones[:3]),
            "insurer_email": ", ".join(emails[:2]),
            "insurer_website": ", ".join(websites[:2]),
            "contact_details": " | ".join(details),
        }

    @staticmethod
    def _ranked_contacts(text: str, pattern: str, normalizer, minimum_positive_score: int) -> list[str]:
        ranked: dict[str, int] = {}
        for match in re.finditer(pattern, text, re.IGNORECASE):
            raw = match.group(0)
            value = normalizer(raw)
            if not value or InsuranceExtractor._looks_like_non_contact_number(value):
                continue
            context = text[max(0, match.start() - 260) : min(len(text), match.end() + 260)]
            score = InsuranceExtractor._contact_context_score(context)
            if score >= minimum_positive_score or not ranked:
                ranked[value] = max(ranked.get(value, -99), score)
        positives = [(value, score) for value, score in ranked.items() if score >= minimum_positive_score]
        selected = positives if positives else list(ranked.items())
        selected.sort(key=lambda item: (-item[1], list(ranked).index(item[0])))
        return [value for value, _score in selected]

    @staticmethod
    def _contact_context_score(context: str) -> int:
        lowered = context.lower()
        positive_terms = [
            "customer helpline",
            "helpline",
            "customer helpdesk",
            "helpdesk",
            "customer care",
            "claim",
            "claims",
            "grievance",
            "support",
            "contact us",
            "contact details for claims",
            "policy servicing",
            "branch contact",
            "toll free",
            "whatsapp number",
            "for any support",
            "reach us",
            "visit us",
            "corporate office",
            "regd. office",
            "seller name",
            "intermediary",
        ]
        negative_terms = [
            "policyholder/proposer",
            "life insured",
            "secondary life",
            "client id",
            "tel no./mobile no.",
            "mobile #",
            "mobile number",
            "telephone:",
            "current residential",
            "permanent residential",
            "customer gstin",
            "email id",
            "proposer",
            "applicant",
            "nominee",
            "annual income",
            "face match score",
        ]
        score = sum(3 for term in positive_terms if term in lowered)
        score -= sum(4 for term in negative_terms if term in lowered)
        return score

    @staticmethod
    def _normalize_phone(value: str) -> str:
        cleaned = re.sub(r"[^\d+]", "", value)
        if cleaned.startswith("+91") and len(cleaned) == 13:
            return cleaned[3:]
        if cleaned.startswith("91") and len(cleaned) == 12:
            return cleaned[2:]
        return cleaned

    @staticmethod
    def _looks_like_non_contact_number(value: str) -> bool:
        digits = re.sub(r"\D", "", value)
        if len(set(digits)) <= 2 and len(digits) > 8:
            return True
        return False

    @staticmethod
    def _extract_people(text: str) -> list[str]:
        lines = [line.strip() for line in text.splitlines()]
        table_names: list[str] = []
        for index, line in enumerate(lines):
            if re.fullmatch(r"Details of Insured Person", line, re.IGNORECASE):
                section = lines[index + 1 : index + 90]
                for row_index, row in enumerate(section):
                    if re.search(r"Contact details|Benefits|Premium|Nominee", row, re.IGNORECASE):
                        break
                    next_one = section[row_index + 1] if row_index + 1 < len(section) else ""
                    next_two = section[row_index + 2] if row_index + 2 < len(section) else ""
                    if (
                        InsuranceExtractor._looks_like_person_name(row)
                        and re.fullmatch(r"[A-Z]?\d{4,}[A-Z0-9-]*", next_one)
                        and InsuranceExtractor._looks_like_date(next_two)
                    ):
                        table_names.append(InsuranceExtractor._clean_person_name(row))
                if table_names:
                    return InsuranceExtractor._dedupe_people(table_names)

        health_table_people = InsuranceExtractor._extract_insured_people_from_health_tables(lines)
        if health_table_people:
            return InsuranceExtractor._dedupe_people(health_table_people)

        labelled_people = InsuranceExtractor._extract_labelled_people(lines)
        if labelled_people:
            return InsuranceExtractor._dedupe_people(labelled_people)

        source = "\n".join(lines[:100])
        candidates: list[str] = []
        skip = {
            "policy",
            "insurance",
            "company",
            "limited",
            "address",
            "premium",
            "sum",
            "date",
            "period",
            "mobile",
            "email",
            "nominee",
            "client",
            "insured",
            "relationship",
            "disease",
            "pre existing",
            "existing",
            "thyroid",
            "disorder",
            "complications",
            "details",
            "certificate",
            "customer care",
        }
        for line in source.splitlines():
            if any(word in line.lower() for word in skip):
                continue
            if InsuranceExtractor._looks_like_person_name(line):
                candidates.append(InsuranceExtractor._clean_person_name(line))
            if len(candidates) == 8:
                break
        return InsuranceExtractor._dedupe_people(candidates)

    @staticmethod
    def _extract_insured_people_from_health_tables(lines: list[str]) -> list[str]:
        people: list[str] = []
        for row_index, row in enumerate(lines[:220]):
            candidate = InsuranceExtractor._normalize_wrapped_name(row, lines[row_index + 1] if row_index + 1 < len(lines) else "")
            if not candidate:
                continue
            lookahead = " ".join(lines[row_index + 1 : row_index + 8])
            if re.search(r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}", lookahead) and re.search(
                r"\b(Self|Spouse|Son|Daughter|Father|Mother|ID Card)\b",
                lookahead,
                re.IGNORECASE,
            ):
                people.append(candidate)
        if people:
            return people

        for index, line in enumerate(lines):
            if not re.search(r"Name of (?:the )?Insured\s*(?:Person)?|Details of Insured Person", line, re.IGNORECASE):
                continue
            section = lines[index + 1 : index + 80]
            for row_index, row in enumerate(section):
                if re.search(r"Nominee|Intermediary|Premium Details|Coverage|Claim Procedure", row, re.IGNORECASE):
                    break
                candidate = InsuranceExtractor._normalize_wrapped_name(row, section[row_index + 1] if row_index + 1 < len(section) else "")
                if not candidate:
                    continue
                lookahead = " ".join(section[row_index + 1 : row_index + 8])
                if re.search(r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|Self|Spouse|Son|Daughter|Father|Mother|ID Card", lookahead, re.IGNORECASE):
                    people.append(candidate)
        return people

    @staticmethod
    def _normalize_wrapped_name(value: str, next_value: str = "") -> str:
        raw = value.strip()
        if not raw or re.search(
            r"Sl\.?|Gender|Date|Relation|Member|ID Card|Sum|Pre-|NIL|WAIVED|COVERED|Company|Since|Disease|Disorder|Complication|Inception|E-mail|Email|Code|Bank|Hospital|Expense|Premium|Details|Dependent|Nominee",
            raw,
            re.IGNORECASE,
        ):
            return ""
        if raw.isupper() and next_value.strip().isupper() and len(next_value.strip()) <= 3:
            raw = raw + next_value.strip().lower()
        raw = raw.replace(".", " ")
        raw = re.sub(r"[^A-Za-z ]", " ", raw)
        raw = re.sub(r"\s+", " ", raw).strip()
        if not raw or not (1 <= len(raw.split()) <= 5):
            return ""
        if len(raw) < 3:
            return ""
        bad = {
            "No",
            "Name",
            "Person",
            "Gender",
            "Date",
            "Relation",
            "Member",
            "Authorised",
            "Signatory",
            "Self",
            "Spouse",
            "Father",
            "Mother",
            "Son",
            "Daughter",
            "None",
            "Nil",
            "Jan",
            "Feb",
            "Mar",
            "Apr",
            "May",
            "Jun",
            "Jul",
            "Aug",
            "Sep",
            "Sept",
            "Oct",
            "Nov",
            "Dec",
            "Co",
            "M",
            "F",
            "Y",
            "Details",
            "Dependent",
        }
        if any(part.title() in bad for part in raw.split()):
            return ""
        return " ".join(part.title() for part in raw.split())

    @staticmethod
    def _extract_labelled_people(lines: list[str]) -> list[str]:
        people: list[str] = []
        labels: list[tuple[str, bool]] = [
            ("Life Insured Name", True),
            ("Secondary Life Insured Name", True),
            ("Life Insured", False),
            ("Secondary Life", False),
            ("Joint Life", False),
            ("Name of Insured", True),
        ]
        stop_words = {
            "policyholder",
            "proposer",
            "nominee",
            "appointee",
            "address",
            "date of birth",
            "gender",
            "age",
            "client id",
            "relationship",
            "identification",
            "pan",
        }
        for index, line in enumerate(lines):
            label_info = next((item for item in labels if re.match(rf"^{re.escape(item[0])}\b", line, re.IGNORECASE)), None)
            if not label_info:
                continue
            label_hit, allow_multiline = label_info
            same_line_value = re.sub(rf"^{re.escape(label_hit)}\s*[:\-]?", "", line, flags=re.IGNORECASE).strip()
            if InsuranceExtractor._looks_like_person_name(same_line_value):
                people.append(InsuranceExtractor._clean_person_name(same_line_value))
                continue
            if not allow_multiline:
                continue
            for nearby in lines[index + 1 : index + 8]:
                lowered = nearby.lower()
                if re.search(r"name of|person whose|insured\)|to be insured", lowered):
                    continue
                if any(word in lowered for word in stop_words):
                    break
                if InsuranceExtractor._looks_like_person_name(nearby):
                    people.append(InsuranceExtractor._clean_person_name(nearby))
                    break
        return people

    @staticmethod
    def _looks_like_person_name(value: str) -> bool:
        clean = re.sub(r"[^A-Za-z .]", " ", value)
        clean = re.sub(r"\s+", " ", clean).strip(" .")
        if not 4 <= len(clean) <= 60:
            return False
        words = clean.split()
        if not 2 <= len(words) <= 5:
            return False
        bad = {
            "name",
            "of",
            "date",
            "birth",
            "relationship",
            "member",
            "spouse",
            "daughter",
            "son",
            "none",
            "company",
            "client",
            "details",
            "policy",
            "benefits",
            "cover",
            "option",
            "clause",
            "website",
            "link",
        }
        if any(word.lower().rstrip(".") in bad for word in words):
            return False
        return all(re.fullmatch(r"[A-Za-z][A-Za-z.]*", word) for word in words)

    @staticmethod
    def _clean_person_name(value: str) -> str:
        clean = re.sub(r"[^A-Za-z .]", " ", value)
        clean = re.sub(r"\s+", " ", clean).strip(" .")
        words = [word.rstrip(".").title() for word in clean.split()]
        if words and words[0].lower() in {"mr", "mrs", "ms", "miss", "dr", "shri", "smt"}:
            words = words[1:]
        return " ".join(words)

    @staticmethod
    def _extract_vehicle_reg_no(text: str) -> str:
        patterns = [
            r"Reg\.?\s*no\.?\s*[:\-]?\s*([A-Z0-9]{8,15})",
            r"Registration\s*number\s+([A-Z0-9]{8,15})",
            r"Vehicle\s*Reg\.?\s*No\.?\s*[:\-]?\s*([A-Z0-9]{8,15})",
            r"Registration\s*No\.?\s*[:\-]?\s*([A-Z0-9]{8,15})",
            r"\b([A-Z]{2}[0-9]{1,2}[A-Z]{1,3}[0-9]{4})\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).upper().strip()
        return ""

    @staticmethod
    def _extract_vehicle_make_model(text: str) -> str:
        # ACKO format: "Bike" or "Car" on one line, make/model on next
        acko_pattern = r"(?:Bike|Car)\s*\n([A-Z0-9\s]+?)(?:\n|Reg|Owner|Insured)"
        match = re.search(acko_pattern, text, re.IGNORECASE)
        if match:
            return re.sub(r"\s+", " ", match.group(1).strip())
        
        # Traditional format
        patterns = [
            r"Make\s*/\s*Model\s*[:\-]?\s*([A-Z0-9\s/]+?)(?:\n|Fuel|Year|Insured|Seating|Cubic)",
            r"Vehicle\s*Make\s*[:\-]?\s*([A-Z0-9\s]+?)(?:\n|Fuel|Year|Insured|Seating|Cubic)",
            r"Model\s*[:\-]?\s*([A-Z0-9\s]+?)(?:\n|Fuel|Year|Insured|Seating|Cubic)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                value = re.sub(r"\s+", " ", match.group(1).strip())
                value = re.sub(r"\s+(Fuel|Type|Year|Insured|Seating|Cubic).*", "", value, flags=re.IGNORECASE)
                return value.strip()
        return ""

    @staticmethod
    def _extract_vehicle_fuel_type(text: str) -> str:
        # ACKO format: "Engine CC/ Fuel type 110/Petrol"
        acko_pattern = r"Engine\s*CC\s*/\s*Fuel\s*type\s*\d+/([A-Za-z]+)"
        match = re.search(acko_pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).strip().title()
        
        # Traditional format
        patterns = [
            r"Fuel\s*Type\s*[:\-]?\s*([A-Za-z]+)",
            r"Fuel\s*[:\-]?\s*([A-Za-z]+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).strip().title()
        return ""

    @staticmethod
    def _extract_vehicle_idv(text: str) -> str:
        # ACKO format: "Insured Value" followed by amount
        acko_pattern = r"Insured\s*Value\s*([0-9,\s]+\.?\d*)"
        match = re.search(acko_pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).replace(",", "").replace(" ", "").strip()
        
        # Traditional format
        patterns = [
            r"Insured\s*Declared\s*Value.*?[:\-]?\s*([0-9,]+\.?\d*)",
            r"IDV\s*[:\-]?\s*([0-9,]+\.?\d*)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
            if match:
                return match.group(1).replace(",", "").strip()
        return ""

    @staticmethod
    def _extract_vehicle_year(text: str) -> str:
        # ACKO format: "Registration year 2011"
        acko_pattern = r"Registration\s*year\s+(\d{4})"
        match = re.search(acko_pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
        
        # Traditional format
        patterns = [
            r"Year\s*of\s*Manufacture\s*[:\-]?\s*(\d{4})",
            r"Manufacturing\s*Year\s*[:\-]?\s*(\d{4})",
            r"Mfg\.?\s*Year\s*[:\-]?\s*(\d{4})",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).strip()
        return ""

    @staticmethod
    def _extract_chassis_engine_no(text: str) -> str:
        # ACKO format: separate lines for Engine number and Chassis number
        acko_engine = r"Engine\s*number\s+([A-Z0-9]+)"
        acko_chassis = r"Chassis\s*number\s+([A-Z0-9]+)"
        
        engine_match = re.search(acko_engine, text, re.IGNORECASE)
        chassis_match = re.search(acko_chassis, text, re.IGNORECASE)
        
        if engine_match and chassis_match:
            return f"{engine_match.group(1).strip()}/{chassis_match.group(1).strip()}"
        elif engine_match:
            return engine_match.group(1).strip()
        elif chassis_match:
            return chassis_match.group(1).strip()
        
        # Traditional format
        patterns = [
            r"Chassis\s*/\s*Engine\s*No\.?\s*[:\-]?\s*([A-Z0-9/]+)",
            r"Chassis\s*No\.?\s*[:\-]?\s*([A-Z0-9]+)",
            r"Engine\s*No\.?\s*[:\-]?\s*([A-Z0-9]+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).strip()
        return ""

    @staticmethod
    def _extract_vehicle_owner(text: str) -> str:
        # ACKO format: "Bike Owner\nName" or "Car Owner\nName"
        acko_patterns = [
            r"Bike\s*Owner\s*\n([A-Z][A-Za-z\s]+?)(?:\n|Reg|Insured|Policy)",
            r"Car\s*Owner\s*\n([A-Z][A-Za-z\s]+?)(?:\n|Reg|Insured|Policy)",
        ]
        for pattern in acko_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                name = re.sub(r"\s+", " ", match.group(1).strip())
                # Clean up multi-line names
                return " ".join(word for word in name.split() if word.strip())
        
        # Traditional format - Policy Holder
        policy_holder_patterns = [
            r"Name\s+of\s+the\s+Policy\s+Holder\s*[:\-]?\s*([A-Z][A-Za-z\s\.]+?)(?:\n|Policy|Address|Contact)",
            r"Policy\s*Holder\s*[:\-]?\s*([A-Z][A-Za-z\s\.]+?)(?:\n|Policy|Address|Contact)",
            r"Insured\s*Name\s*[:\-]?\s*([A-Z][A-Za-z\s\.]+?)(?:\n|Policy|Address|Contact)",
        ]
        for pattern in policy_holder_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                name = re.sub(r"\s+", " ", match.group(1).strip())
                return name
        
        # Traditional format - Owner
        traditional_patterns = [
            r"Owner\s*Name\s*[:\-]?\s*([A-Z][A-Za-z\s]+)",
            r"Vehicle\s*Owner\s*[:\-]?\s*([A-Z][A-Za-z\s]+)",
            r"Owner\s*[:\-]?\s*([A-Z][A-Za-z\s]+)",
        ]
        for pattern in traditional_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                name = re.sub(r"\s+", " ", match.group(1).strip())
                return name
        return ""

    @staticmethod
    def _dedupe_people(values: list[str]) -> list[str]:
        people: list[str] = []
        for value in values:
            if value and value not in people:
                people.append(value)
        return people[:8]

    @staticmethod
    def _looks_like_date(value: str) -> bool:
        return bool(
            re.fullmatch(
                r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}[-/ ](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*[-/ ]\d{2,4}",
                value.strip(),
                re.IGNORECASE,
            )
        )


class CSVManager:
    @staticmethod
    def save_to_csv(data: dict[str, str], csv_path: Path) -> None:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerow({field: data.get(field, "") for field in FIELDS})

    @staticmethod
    def read_csv_bytes(csv_bytes: bytes) -> dict[str, str]:
        text = csv_bytes.decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(text)))
        return dict(rows[0]) if rows else {}

    @staticmethod
    def read_csv_file(csv_path: Path) -> dict[str, str]:
        return CSVManager.read_csv_bytes(csv_path.read_bytes())

    @staticmethod
    def list_csv_files(csv_dir: Path) -> list[Path]:
        if not csv_dir.exists():
            return []
        return sorted(path for path in csv_dir.glob("*.csv") if path.is_file())


class InsuranceBot:
    def __init__(self, drive_manager: DriveManager, csv_manager: CSVManager):
        self.drive = drive_manager
        self.csv = csv_manager
        self.default_folder_id = _cfg("GOOGLE_DRIVE_ID")
        self.default_chat_id = str(_cfg("TELE_GROUP_ID", "") or "")
        self.poll_seconds = int(_cfg("INSURANCE_DRIVE_POLL_SECONDS", 300))
        self.reminder_poll_seconds = int(_cfg("INSURANCE_REMINDER_POLL_SECONDS", 3600))
        self.reminder_days = tuple(int(day) for day in _cfg("INSURANCE_REMINDER_DAYS", [60, 30, 15, 7, 2]))
        self.local_root = Path(_cfg("INSURANCE_LOCAL_CSV_ROOT", "policy_csvs"))
        self.profiles_path = self.local_root / "profiles.json"
        self._sync_lock = threading.Lock()
        self._reminder_lock = threading.Lock()
        self._profile_lock = threading.Lock()
        self._last_pdf_snapshot: dict[str, dict[str, str]] = {}
        self.application = None

    def start_bot(self) -> None:
        if not HAS_TELEGRAM:
            raise RuntimeError(f"{TELEGRAM_IMPORT_ERROR}. Install with: pip install -r requirements.txt")
        try:
            self.application = Application.builder().token(_cfg("TELE_BOT_TOKEN")).build()
        except AttributeError as exc:
            raise RuntimeError(
                "Telegram bot startup failed. This is usually an incompatible python-telegram-bot version "
                "for the installed Python runtime. Run: pip install --upgrade -r requirements.txt"
            ) from exc
        self.application.add_handler(CommandHandler("start", self.start_command))
        self.application.add_handler(CommandHandler("setup", self.setup_command))
        self.application.add_handler(CommandHandler("refresh", self.refresh_command))
        self.application.add_handler(CallbackQueryHandler(self.button_callback))
        self._start_drive_polling()
        self._start_daily_refresh()
        self._start_reminder_polling()
        self.application.run_polling()

    async def start_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        profile = self._profile_from_update(update)
        if profile:
            await update.message.reply_text("Select a policy type:", reply_markup=self._keyboard())
            return
        if self._is_private_chat(update):
            await update.message.reply_text(
                "Please create a Telegram group with your family members, add this bot to that group, "
                "then send /setup with your Google Drive folder link inside that group."
            )
            return
        await update.message.reply_text(
            "This group is not set up yet. Share the Drive folder with aravind.smoorthy@gmail.com as Viewer, "
            "then send /setup followed by the Google Drive folder link."
        )

    async def setup_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self._is_private_chat(update):
            await update.message.reply_text(
                "⚠️ You're setting up from a private chat. For maximum benefit, use a family Telegram group so all members can access policy data.\n\n"
                "To continue in private chat, send /setup followed by your Google Drive folder link.\n\n"
                "To set up in a group instead: Create a family Telegram group, add family members and this bot, then send /setup with the Drive link there."
            )
        if not context.args:
            await update.message.reply_text(
                "📋 SETUP INSTRUCTIONS:\n\n"
                "1. Create a Google Drive folder for your insurance PDFs\n"
                "2. Upload all insurance policy PDFs to that folder. Name them meaningfully:\n\n"
                "   📌 TERM Insurance: TERM_<NAME> (e.g., TERM_LIC, TERM_HDFC)\n"
                "   📌 Family Health: FAMILY_HEALTH_<TYPE> (e.g., FAMILY_HEALTH_BASE, FAMILY_HEALTH_TOPUP)\n"
                "   📌 Parents Health: PARENTS_HEALTH_<TYPE> (e.g., PARENTS_HEALTH_BASE, PARENTS_HEALTH_TOPUP)\n"
                "   📌 Vehicle Insurance: VEHICLE_<TYPE> (e.g., VEHICLE_CAR_COMPREHENSIVE, VEHICLE_BIKE_TP)\n\n"
                "3. Share the folder:\n"
                "   - Right-click the folder → Share\n"
                "   - Enter: aravind.smoorthy@gmail.com\n"
                "   - Set permission to 'Viewer'\n"
                "   - Click Send\n"
                "4. Copy the folder link:\n"
                "   - Right-click the folder → Share → Copy link\n"
                "5. Send /setup followed by that folder link"
            )
            return
        drive_link = " ".join(context.args).strip()
        folder_id = self._extract_drive_folder_id(drive_link)
        if not folder_id:
            await update.message.reply_text("I could not read a Google Drive folder ID from that link. Please send the folder link.")
            return
        try:
            pdf_count = await asyncio.to_thread(lambda: len(self.drive.list_pdfs(folder_id)))
        except Exception as exc:
            await update.message.reply_text(
                "I could not access that Drive folder. Please share it with aravind.smoorthy@gmail.com as Viewer "
                f"and try /setup again. Error: {exc}"
            )
            return
        profile = self._save_profile_for_update(update, folder_id, drive_link)
        await update.message.reply_text(
            f"Setup complete. Found {pdf_count} PDF(s) in Drive. Use REFRESH to process them.",
            reply_markup=self._keyboard(),
        )
        bot_token = _cfg("TELE_BOT_TOKEN")
        master_telegram_id = _cfg("MASTER_TELEGRAM_ID", "")
        if bot_token and master_telegram_id:
            self._send_telegram_message(bot_token, master_telegram_id, f"New registration: {profile.chat_title} ({profile.chat_id})")

    async def refresh_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        profile = self._profile_from_update(update)
        if not profile:
            await self._reply_setup_needed(update)
            return
        await update.message.reply_text("Refreshing all policy PDFs from Drive...")
        try:
            processed = await asyncio.to_thread(self.process_all_policies, profile)
            await update.message.reply_text(f"Refresh complete. Processed {processed} PDF(s).", reply_markup=self._keyboard())
        except Exception as exc:
            await update.message.reply_text(f"Refresh failed: {exc}", reply_markup=self._keyboard())

    async def button_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        profile = self._profile_from_update(update)
        if not profile:
            await query.edit_message_text(
                "This group is not set up yet. Share the Drive folder with aravind.smoorthy@gmail.com as Viewer, "
                "then send /setup followed by the Google Drive folder link."
            )
            return
        if query.data == "REFRESH":
            await query.edit_message_text("Refreshing all policy PDFs from Drive...")
            try:
                processed = await asyncio.to_thread(self.process_all_policies, profile)
                await query.edit_message_text(
                    f"Files available at {self._drive_folder_url(profile)} \nRefresh complete. Processed {processed} PDF(s).",
                    reply_markup=self._keyboard(),
                )
            except Exception as exc:
                await query.edit_message_text(f"Refresh failed: {exc}", reply_markup=self._keyboard())
            return

        try:
            message = await asyncio.to_thread(self.format_category_from_cache, query.data, profile)
            await query.edit_message_text(
                message+f"\nFiles available at {self._drive_folder_url(profile)}",
                reply_markup=self._keyboard(),
                parse_mode="HTML",
            )
        except Exception as exc:
            await query.edit_message_text(f"Could not load data: {exc}", reply_markup=self._keyboard())

    @staticmethod
    def _keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=data)] for label, data in BUTTONS])

    def process_all_policies(self, profile: UserProfile | None = None) -> int:
        profile = profile or self._default_profile()
        with self._sync_lock:
            extractor = InsuranceExtractor()
            processed = 0
            pdf_files = self.drive.list_pdfs(profile.drive_folder_id)
            pdf_stems = {Path(pdf.name).stem for pdf in pdf_files}
            
            for pdf_file in pdf_files:
                self._process_pdf_file(extractor, pdf_file, profile)
                processed += 1
            
            # Delete orphaned CSVs (CSVs without corresponding PDFs)
            self._cleanup_orphaned_csvs(pdf_stems, profile)
            
            self._last_pdf_snapshot[profile.chat_id] = self._current_pdf_snapshot(profile)
            return processed

    def format_category_from_cache(self, category: str, profile: UserProfile | None = None) -> str:
        profile = profile or self._default_profile()
        matching = self._matching_local_csv_files(category, profile)
        if not matching:
            return f"No extracted data found for {category}. Use REFRESH after adding PDFs."
        sections = [category.replace("_", " ")]
        for csv_file in matching:
            data = self.csv.read_csv_file(csv_file)
            sections.append(self._format_policy_table(data))
        return "\n\n".join(sections)

    def format_category_from_drive(self, category: str, profile: UserProfile | None = None) -> str:
        return self.format_category_from_cache(category, profile)

    def poll_once_for_changes(self, profile: UserProfile | None = None) -> int:
        profile = profile or self._default_profile()
        current = self._current_pdf_snapshot(profile)
        previous = self._last_pdf_snapshot.get(profile.chat_id)
        if previous is None:
            self._last_pdf_snapshot[profile.chat_id] = current
            return 0
        if current != previous:
            return self.process_all_policies(profile)
        return 0

    def _process_pdf_file(self, extractor: InsuranceExtractor, pdf_file: DriveFile, profile: UserProfile) -> None:
        pdf_bytes = self.drive.download_file(pdf_file.id)
        data = extractor.extract_from_pdf(pdf_bytes, pdf_file.name)
        csv_name = f"{Path(pdf_file.name).stem}.csv"
        csv_path = self._local_csv_dir(profile) / csv_name
        self.csv.save_to_csv(data, csv_path)
        logger.info(f"Processed {pdf_file.name} -> {csv_path}")

    def _matching_local_csv_files(self, category: str, profile: UserProfile) -> list[Path]:
        csvs = self.csv.list_csv_files(self._local_csv_dir(profile))
        if category == "TERM":
            return sorted([path for path in csvs if "TERM" in path.name.upper()], key=lambda path: path.name)
        if category == "FAMILY_HEALTH":
            return sorted([path for path in csvs if path.name.upper().startswith("FAMILY_")], key=lambda path: path.name)
        if category == "PARENTS_HEALTH":
            return sorted([path for path in csvs if path.name.upper().startswith("PARENTS_")], key=lambda path: path.name)
        if category == "VEHICLE":
            return sorted([path for path in csvs if "VEHICLE" in path.name.upper() or "CAR" in path.name.upper() or "BIKE" in path.name.upper()], key=lambda path: path.name)
        return []

    def _cleanup_orphaned_csvs(self, pdf_stems: set[str], profile: UserProfile) -> None:
        """Delete CSV files that don't have corresponding PDFs in Drive."""
        csv_dir = self._local_csv_dir(profile)
        if not csv_dir.exists():
            return
        for csv_file in csv_dir.glob("*.csv"):
            csv_stem = csv_file.stem
            if csv_stem not in pdf_stems:
                try:
                    csv_file.unlink()
                    logger.info(f"Deleted orphaned CSV: {csv_file.name}")
                except Exception as exc:
                    logger.error(f"Failed to delete orphaned CSV {csv_file.name}: {exc}")

    def _current_pdf_snapshot(self, profile: UserProfile) -> dict[str, str]:
        return {file.id: file.modified_time for file in self.drive.list_pdfs(profile.drive_folder_id)}

    def _start_drive_polling(self) -> None:
        def loop() -> None:
            while True:
                time.sleep(self.poll_seconds)
                try:
                    for profile in self._all_profiles():
                        processed = self.poll_once_for_changes(profile)
                        if processed:
                            logger.info(f"Drive change detected for {profile.chat_id}. Refreshed {processed} PDF(s).")
                            bot_token = _cfg("TELE_BOT_TOKEN")
                            if bot_token:
                                self._send_telegram_message(bot_token, profile.chat_id, f"Drive change detected. Refreshed {processed} PDF(s).")
                except Exception as exc:
                    logger.error(f"Drive poll failed: {exc}")

        threading.Thread(target=loop, daemon=True, name="drive-policy-poller").start()

    def _start_daily_refresh(self) -> None:
        """Run a full refresh once per day at midnight."""
        def loop() -> None:
            while True:
                # Calculate seconds until next midnight
                now = datetime.now()
                next_midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                seconds_until_midnight = (next_midnight - now).total_seconds()
                time.sleep(seconds_until_midnight)
                
                try:
                    for profile in self._all_profiles():
                        processed = self.process_all_policies(profile)
                        logger.info(f"Daily refresh for {profile.chat_id}. Processed {processed} PDF(s).")
                except Exception as exc:
                    logger.error(f"Daily refresh failed: {exc}")
                    master_telegram_id = _cfg("MASTER_TELEGRAM_ID", "")
                    bot_token = _cfg("TELE_BOT_TOKEN")
                    if master_telegram_id and bot_token:
                        self._send_telegram_message(bot_token, master_telegram_id, f"Daily refresh failed: {exc}")

        threading.Thread(target=loop, daemon=True, name="daily-refresh").start()

    def _start_reminder_polling(self) -> None:
        def loop() -> None:
            while True:
                try:
                    sent = self.send_due_policy_reminders()
                    if sent:
                        logger.info(f"Sent {sent} policy renewal reminder(s).")
                except Exception as exc:
                    logger.error(f"Policy reminder check failed: {exc}")
                time.sleep(self.reminder_poll_seconds)

        threading.Thread(target=loop, daemon=True, name="policy-reminder-poller").start()

    def send_due_policy_reminders(self, today: date | None = None, profile: UserProfile | None = None) -> int:
        bot_token = _cfg("TELE_BOT_TOKEN")
        if not bot_token:
            return 0

        today = today or date.today()
        sent_count = 0
        with self._reminder_lock:
            profiles = [profile] if profile else self._all_profiles()
            for item in profiles:
                sent_state = self._load_reminder_state(item)
                profile_sent = 0
                for csv_path in self.csv.list_csv_files(self._local_csv_dir(item)):
                    data = self.csv.read_csv_file(csv_path)
                    due_date = self._parse_policy_date(data.get("policy_end_date", ""))
                    if not due_date:
                        continue
                    days_left = (due_date - today).days
                    if days_left not in self.reminder_days:
                        continue
                    reminder_key = self._reminder_key(data, due_date, days_left)
                    if reminder_key in sent_state:
                        continue
                    self._send_telegram_message(
                        bot_token,
                        item.chat_id,
                        self._format_reminder_message(data, due_date, days_left),
                    )
                    sent_state[reminder_key] = datetime.now().isoformat(timespec="seconds")
                    sent_count += 1
                    profile_sent += 1
                if profile_sent:
                    self._save_reminder_state(item, sent_state)
        return sent_count

    def _load_reminder_state(self, profile: UserProfile) -> dict[str, str]:
        path = self._reminder_state_path(profile)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_reminder_state(self, profile: UserProfile, state: dict[str, str]) -> None:
        path = self._reminder_state_path(profile)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")

    def _profile_from_update(self, update: Update) -> UserProfile | None:
        chat = update.effective_chat
        if not chat:
            return None
        chat_id = str(chat.id)
        saved = self._load_profiles().get(chat_id)
        if saved:
            return saved
        if chat_id == self.default_chat_id and self.default_folder_id:
            return self._default_profile(getattr(chat, "title", "") or "")
        return None

    def _save_profile_for_update(self, update: Update, folder_id: str, drive_link: str) -> UserProfile:
        chat = update.effective_chat
        chat_id = str(chat.id)
        now = datetime.now().isoformat(timespec="seconds")
        profiles = self._load_profiles()
        existing = profiles.get(chat_id)
        current_title = getattr(chat, "title", "") or ""
        title = current_title or (existing.chat_title if existing else "")
        local_folder = existing.local_folder if existing else f"telegram_{chat_id}"
        profile = UserProfile(
            chat_id=chat_id,
            drive_folder_id=folder_id,
            drive_link=drive_link,
            local_folder=local_folder,
            chat_title=title,
            created_at=existing.created_at if existing else now,
            updated_at=now,
        )
        profiles[chat_id] = profile
        self._save_profiles(profiles)
        return profile

    def _default_profile(self, chat_title: str = "") -> UserProfile:
        return UserProfile(
            chat_id=self.default_chat_id or "default",
            drive_folder_id=self.default_folder_id,
            drive_link=self._drive_folder_url_from_id(self.default_folder_id),
            local_folder=_safe_path_name(_cfg("INSURANCE_USER_FOLDER", f"telegram_{self.default_chat_id or self.default_folder_id}")),
            chat_title=chat_title,
            created_at="config",
            updated_at="config",
        )

    def _all_profiles(self) -> list[UserProfile]:
        profiles = self._load_profiles()
        all_profiles = list(profiles.values())
        if self.default_folder_id:
            default = self._default_profile()
            if default.chat_id not in profiles:
                all_profiles.insert(0, default)
        return all_profiles

    def _load_profiles(self) -> dict[str, UserProfile]:
        with self._profile_lock:
            if not self.profiles_path.exists():
                return {}
            try:
                raw = json.loads(self.profiles_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {}
            profiles: dict[str, UserProfile] = {}
            for chat_id, item in raw.items():
                if not isinstance(item, dict) or not item.get("drive_folder_id"):
                    continue
                profiles[str(chat_id)] = UserProfile(
                    chat_id=str(item.get("chat_id") or chat_id),
                    drive_folder_id=str(item.get("drive_folder_id", "")),
                    local_folder=str(item.get("local_folder") or f"telegram_{chat_id}"),
                    drive_link=str(item.get("drive_link", "")),
                    chat_title=str(item.get("chat_title", "")),
                    created_at=str(item.get("created_at", "")),
                    updated_at=str(item.get("updated_at", "")),
                )
            return profiles

    def _save_profiles(self, profiles: dict[str, UserProfile]) -> None:
        with self._profile_lock:
            self.profiles_path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                chat_id: {
                    "chat_id": profile.chat_id,
                    "drive_folder_id": profile.drive_folder_id,
                    "drive_link": profile.drive_link,
                    "local_folder": profile.local_folder,
                    "chat_title": profile.chat_title,
                    "created_at": profile.created_at,
                    "updated_at": profile.updated_at,
                }
                for chat_id, profile in sorted(profiles.items())
            }
            self.profiles_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")

    def _local_csv_dir(self, profile: UserProfile) -> Path:
        return self.local_root / _safe_path_name(profile.local_folder)

    def _reminder_state_path(self, profile: UserProfile) -> Path:
        return self._local_csv_dir(profile) / "reminders_sent.json"

    @staticmethod
    def _is_private_chat(update: Update) -> bool:
        chat = update.effective_chat
        return bool(chat and getattr(chat, "type", "") == "private")

    async def _reply_setup_needed(self, update: Update) -> None:
        if self._is_private_chat(update):
            await update.message.reply_text(
                "Please create a Telegram group with your family members, add this bot to that group, "
                "then send /setup with your Google Drive folder link inside that group."
            )
            return
        await update.message.reply_text(
            "This group is not set up yet. Share the Drive folder with aravind.smoorthy@gmail.com as Viewer, "
            "then send /setup followed by the Google Drive folder link."
        )

    def _drive_folder_url(self, profile: UserProfile) -> str:
        return profile.drive_link or self._drive_folder_url_from_id(profile.drive_folder_id)

    @staticmethod
    def _drive_folder_url_from_id(folder_id: str) -> str:
        return f"https://drive.google.com/drive/folders/{folder_id}"

    @staticmethod
    def _extract_drive_folder_id(value: str) -> str:
        text = value.strip()
        parsed = parse.urlparse(text)
        if parsed.query:
            query_id = parse.parse_qs(parsed.query).get("id", [""])[0]
            if query_id:
                return query_id
        match = re.search(r"/folders/([A-Za-z0-9_-]+)", text)
        if match:
            return match.group(1)
        match = re.fullmatch(r"[A-Za-z0-9_-]{20,}", text)
        return match.group(0) if match else ""

    @staticmethod
    def _parse_policy_date(value: str) -> date | None:
        cleaned = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", value.strip(), flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+", " ", cleaned.replace(",", " "))
        if not cleaned:
            return None
        formats = [
            "%d/%m/%Y",
            "%d-%m-%Y",
            "%d.%m.%Y",
            "%d/%m/%y",
            "%d-%m-%y",
            "%d/%b/%Y",
            "%d/%B/%Y",
            "%d/%b/%y",
            "%d/%B/%y",
            "%d %b %Y",
            "%d %B %Y",
            "%d %b %y",
            "%d %B %y",
            "%d-%b-%Y",
            "%d-%B-%Y",
            "%d-%b-%y",
            "%d-%B-%y",
            "%Y-%m-%d",
        ]
        for fmt in formats:
            try:
                return datetime.strptime(cleaned, fmt).date()
            except ValueError:
                pass
        return None

    @staticmethod
    def _reminder_key(data: dict[str, str], due_date: date, days_left: int) -> str:
        policy_id = data.get("policy_number") or data.get("certificate_number") or data.get("policy_name") or data.get("source_pdf")
        return "|".join([str(policy_id), due_date.isoformat(), str(days_left)])

    @staticmethod
    def _format_reminder_message(data: dict[str, str], due_date: date, days_left: int) -> str:
        policy_name = data.get("policy_name") or data.get("source_pdf") or "Policy"
        number = data.get("policy_number") or data.get("certificate_number") or "N/A"
        insurer = data.get("insurer_name") or "N/A"
        people = data.get("people_assured") or "N/A"
        due_text = due_date.strftime("%d-%b-%Y")
        lines = [
            f"Policy renewal reminder: {days_left} day(s) left",
            f"Policy: {policy_name}",
            f"Number: {number}",
            f"Insurer: {insurer}",
            f"People: {people}",
            f"Due date: {due_text}",
        ]
        return "<pre>" + html.escape("\n".join(lines)) + "</pre>"

    @staticmethod
    def _send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
        payload = parse.urlencode({"chat_id": chat_id, "text": text, "parse_mode": "HTML"}).encode("utf-8")
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        with request.urlopen(request.Request(url, data=payload, method="POST"), timeout=30) as response:
            response.read()

    @staticmethod
    def _format_policy_table(data: dict[str, str]) -> str:
        rows = [
            ("Policy", data.get("policy_name")),
            ("Kind", data.get("policy_kind")),
            ("Coverage", data.get("coverage_type")),
            ("Number", data.get("policy_number")),
            ("Group no", data.get("group_policy_number")),
            ("Certificate", data.get("certificate_number")),
            ("Sum assured", data.get("sum_assured")),
            ("People", data.get("people_assured")),
            ("Start", data.get("policy_start_date")),
            ("End", data.get("policy_end_date")),
            ("Insurer", data.get("insurer_name")),
            ("Contact", data.get("contact_details") or data.get("insurer_contact")),
        ]
        # Add vehicle-specific fields if this is a vehicle policy
        if data.get("policy_kind") == "VEHICLE":
            vehicle_rows = [
                ("Reg No", data.get("vehicle_reg_no")),
                ("Make/Model", data.get("vehicle_make_model")),
                ("Fuel Type", data.get("vehicle_fuel_type")),
                ("IDV", data.get("vehicle_idv")),
                ("Year", data.get("vehicle_year")),
                ("Chassis/Engine", data.get("chassis_engine_no")),
            ]
            # Insert vehicle fields after "Kind" and before "Coverage"
            insert_index = 2
            for label, value in reversed(vehicle_rows):
                if value:
                    rows.insert(insert_index, (label, value))
        visible = [(label, value) for label, value in rows if value]
        if not visible:
            return "No fields extracted."
        width = max(len(label) for label, _value in visible)
        table = "\n".join(f"{label:<{width}} : {value}" for label, value in visible)
        return f"<pre>{html.escape(table)}</pre>"


def run_offline_test() -> None:
    """Run a local extraction/CSV test without Drive/Telegram."""
    sample_text = """
    Insurer: Example Health Insurance Limited
    Policy Number: HLT/123456789
    Sum Insured: INR 10,00,000
    Policy Period: From 01/04/2026 To 31/03/2027
    Customer Care: 9876543210
    Insured Members:
    Arvind Murthy
    Meera Murthy
    """
    pdf_path = Path(tempfile.gettempdir()) / "FAMILY_BASE.pdf"
    csv_path = Path(tempfile.gettempdir()) / "FAMILY_BASE.csv"
    if HAS_PYMUPDF:
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((72, 72), sample_text, fontsize=11)
            pdf_bytes = doc.tobytes()
            doc.save(pdf_path)
        data = InsuranceExtractor().extract_from_pdf(pdf_bytes, pdf_path.name)
        source = f"{pdf_path} -> {csv_path}"
    else:
        data = InsuranceExtractor().extract_from_text(sample_text)
        data.update(InsuranceExtractor.infer_from_filename(pdf_path.name))
        data["source_pdf"] = pdf_path.name
        data["policy_name"] = pdf_path.stem
        data = {field: data.get(field, "") for field in FIELDS}
        source = f"text fallback -> {csv_path}"
    CSVManager.save_to_csv(data, csv_path)
    read_back = CSVManager.read_csv_bytes(csv_path.read_bytes())
    required = ["policy_number", "sum_assured", "people_assured", "policy_start_date", "policy_end_date", "insurer_contact"]
    missing = [field for field in required if not read_back.get(field)]
    if missing:
        raise AssertionError(f"Offline extraction missed fields: {', '.join(missing)}")
    logger.info(f"Offline test passed: {source}")
    logger.info(InsuranceBot._format_policy_table(read_back))


def main() -> None:
    parser = argparse.ArgumentParser(description="Insurance policy Drive/Telegram bot")
    parser.add_argument("--offline-test", action="store_true", help="Run a local extraction test without Drive or Telegram")
    parser.add_argument("--refresh-once", action="store_true", help="Process Drive PDFs once and exit")
    args = parser.parse_args()

    if args.offline_test:
        run_offline_test()
        return

    credentials_path = _cfg("GOOGLE_CREDENTIALS_PATH", "api-try-389907-ccaac771676d.json")
    auth_mode = _cfg("GOOGLE_AUTH_MODE", "service_account")
    token_path = _cfg("GOOGLE_TOKEN_PATH", "google_token.json")
    bot = InsuranceBot(DriveManager(credentials_path, auth_mode=auth_mode, token_path=token_path), CSVManager())
    processed = bot.process_all_policies()
    logger.info(f"Initial Drive refresh complete. Processed {processed} PDF(s).")
    if args.refresh_once:
        return
    bot.start_bot()


if __name__ == "__main__":
    main()
