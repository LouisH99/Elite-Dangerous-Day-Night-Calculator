#!/usr/bin/env python3
"""
Elite Dangerous Day/Night Calculator - local HTTP API

Run locally:
  uvicorn elite_daynight_api:app --reload --host 127.0.0.1 --port 8000

Environment:
  ELITE_DAYNIGHT_DB=/path/to/elite_daynight.db

This API is intentionally small and local-first. It uses the compact SQLite
database and the separated v16 model module.
"""
from __future__ import annotations

import os
import json
import re
import sqlite3
import threading
import time
import uuid
import urllib.parse
from datetime import timedelta
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, validator

import elite_daynight_db as dbmod
import elite_daynight_model_v16 as model

DB_PATH = os.environ.get(
    "ELITE_DAYNIGHT_DB",
    os.path.join(os.path.dirname(__file__), "elite_daynight.db"),
)
SQLITE_TIMEOUT_SECONDS = float(os.environ.get("ELITE_DAYNIGHT_SQLITE_TIMEOUT", "10"))
SQLITE_BUSY_TIMEOUT_MS = int(SQLITE_TIMEOUT_SECONDS * 1000)


def env_bool(name: str, default: bool = True) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off", "disabled"}


def env_float(name: str, default: float, low: Optional[float] = None, high: Optional[float] = None) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except Exception:
        value = float(default)
    if low is not None:
        value = max(float(low), value)
    if high is not None:
        value = min(float(high), value)
    return float(value)


def env_int(name: str, default: int, low: Optional[int] = None, high: Optional[int] = None) -> int:
    try:
        value = int(float(os.environ.get(name, str(default))))
    except Exception:
        value = int(default)
    if low is not None:
        value = max(int(low), value)
    if high is not None:
        value = min(int(high), value)
    return int(value)


PUBLIC_POI_SUBMISSIONS_ENABLED = env_bool("ELITE_DAYNIGHT_PUBLIC_POI_SUBMISSIONS_ENABLED", True)
RAZZ_RACING_LIST_URL = os.environ.get("ELITE_DAYNIGHT_RAZZ_RACING_LIST_URL", "https://razzserver.com/razapis/getTTList/LEADERBOARD")
RAZZ_RACING_DATA_URL_PREFIX = os.environ.get("ELITE_DAYNIGHT_RAZZ_RACING_DATA_URL_PREFIX", "https://razzserver.com/razapis/getTTData/LEADERBOARD%3C%7C%3E")
DB_WRITE_RETRIES = int(os.environ.get("ELITE_DAYNIGHT_DB_WRITE_RETRIES", "5"))
DB_WRITE_RETRY_BASE_SECONDS = float(os.environ.get("ELITE_DAYNIGHT_DB_WRITE_RETRY_BASE_SECONDS", "0.08"))
POI_TRANSITION_CACHE_ENABLED = env_bool("ELITE_DAYNIGHT_POI_TRANSITION_CACHE_ENABLED", True)
POI_TRANSITION_CACHE_VERSION = "v1"
POI_CACHE_NORMAL_LOOKAHEAD_HOURS = env_float("ELITE_DAYNIGHT_POI_CACHE_NORMAL_LOOKAHEAD_HOURS", 72.0, 1.0, 8760.0)
POI_CACHE_PREFETCH_HOURS = env_float("ELITE_DAYNIGHT_POI_CACHE_PREFETCH_HOURS", 24.0, 0.0, 8760.0)
POI_CACHE_PAST_MARGIN_HOURS = env_float("ELITE_DAYNIGHT_POI_CACHE_PAST_MARGIN_HOURS", 1.0, 0.0, 168.0)
POI_CACHE_REFRESH_MARGIN_HOURS = env_float("ELITE_DAYNIGHT_POI_CACHE_REFRESH_MARGIN_HOURS", 6.0, 0.0, 8760.0)
POI_CACHE_EXTENDED_REFRESH_MARGIN_HOURS = env_float("ELITE_DAYNIGHT_POI_CACHE_EXTENDED_REFRESH_MARGIN_HOURS", 336.0, 0.0, 8760.0)
POI_CACHE_MAX_AGE_HOURS = env_float("ELITE_DAYNIGHT_POI_CACHE_MAX_AGE_HOURS", 24.0, 0.0, 8760.0)
POI_CACHE_MAX_EXTENDED_HOURS = env_float("ELITE_DAYNIGHT_POI_CACHE_MAX_EXTENDED_HOURS", model.DEFAULT_MAX_EXTENDED_PREDICTION_HOURS, 1.0, 8760.0)
POI_CACHE_MAX_CROSSINGS = env_int("ELITE_DAYNIGHT_POI_CACHE_MAX_CROSSINGS", 512, 8, 5000)
PREDICTION_CACHE_ENABLED = env_bool("ELITE_DAYNIGHT_PREDICTION_CACHE_ENABLED", False)
RACE_CACHE_DAILY_REFRESH_ENABLED = env_bool("ELITE_DAYNIGHT_RACE_CACHE_DAILY_REFRESH_ENABLED", True)
RACE_CACHE_DAILY_REFRESH_UTC_HOUR = env_int("ELITE_DAYNIGHT_RACE_CACHE_DAILY_REFRESH_UTC_HOUR", 4, 0, 23)
RACE_CACHE_DAILY_REFRESH_MAX_PER_RUN = env_int("ELITE_DAYNIGHT_RACE_CACHE_DAILY_REFRESH_MAX_PER_RUN", 1000, 1, 10000)
RAZZ_AUTO_IMPORT_ENABLED = env_bool("ELITE_DAYNIGHT_RAZZ_AUTO_IMPORT_ENABLED", True)
RAZZ_AUTO_IMPORT_LIMIT = env_int("ELITE_DAYNIGHT_RAZZ_AUTO_IMPORT_LIMIT", 1000, 1, 10000)
RAZZ_AUTO_IMPORT_MISSING_SYSTEMS = env_bool("ELITE_DAYNIGHT_RAZZ_AUTO_IMPORT_MISSING_SYSTEMS", True)
# V0.208 automation is deliberately conservative.  In shadow mode it only
# calculates and stores recommendations; it never changes review_status.
AUTOMATION_MODE = os.environ.get("ELITE_DAYNIGHT_AUTOMATION_MODE", "shadow").strip().lower()
AUTOMATION_BATCH_LIMIT = int(os.environ.get("ELITE_DAYNIGHT_AUTOMATION_BATCH_LIMIT", "200"))
AUTO_REFIT_APPROVED_ON_APPROVAL = env_bool("ELITE_DAYNIGHT_AUTO_REFIT_APPROVED_ON_APPROVAL", True)
AUTO_REFIT_APPROVED_MIN_OBSERVATIONS = env_int("ELITE_DAYNIGHT_AUTO_REFIT_APPROVED_MIN_OBSERVATIONS", 3, 1, 100)
AUTO_REFIT_APPROVED_USE_HEADING = env_bool("ELITE_DAYNIGHT_AUTO_REFIT_APPROVED_USE_HEADING", True)
AUTO_REFIT_APPROVED_TIME_WEIGHTING = env_bool("ELITE_DAYNIGHT_AUTO_REFIT_APPROVED_TIME_WEIGHTING", True)
OBSERVATION_SPACING_TARGET_FRACTION = env_float("ELITE_DAYNIGHT_OBSERVATION_SPACING_TARGET_FRACTION", 0.05, 0.001, 0.5)
OBSERVATION_SPACING_MIN_WAIT_HOURS = env_float("ELITE_DAYNIGHT_OBSERVATION_SPACING_MIN_WAIT_HOURS", 6.0, 0.0, 24.0 * 30.0)
OBSERVATION_SPACING_MAX_WAIT_HOURS = env_float("ELITE_DAYNIGHT_OBSERVATION_SPACING_MAX_WAIT_HOURS", 168.0, 1.0, 24.0 * 365.0)
OBSERVATION_SPACING_TARGET_DEGREES = OBSERVATION_SPACING_TARGET_FRACTION * 360.0

WRITE_LOCK = threading.RLock()

# Background provisional fitting keeps slow Raspberry Pi CPUs from making users
# wait after submitting an observation. SQLite serializes fit claims across API
# processes. The reviewed model remains the default public model.
PROVISIONAL_JOB_LOCK = threading.RLock()
PROVISIONAL_WORKER_THREAD: Optional[threading.Thread] = None
FIT_JOB_LEASE_SECONDS = 300
FIT_JOB_HEARTBEAT_SECONDS = 15
FIT_JOB_WAKEUP = threading.Event()
RACE_CACHE_REFRESH_LOCK = threading.RLock()
RACE_CACHE_REFRESH_WORKER_STARTED = False

ALLOWED_REVIEW = {"new", "approved", "rejected", "needs_check", "corrected"}
ALLOWED_OBSERVATIONS = {"sunrise", "sunset", "horizon", "rise", "set", "elevation", "altitude", "sun_altitude", "alt", "day", "night"}
ALLOWED_QUALITY = {"high", "medium", "low"}
ALLOWED_FEEDBACK_TYPES = {"bug", "idea"}
ALLOWED_FEEDBACK_STATUS = {"new", "seen", "planned", "done", "closed"}

app = FastAPI(
    title="Elite Dangerous Day/Night Calculator API",
    version="0.227",
    description="Local-first API for systems, bodies, observations, fitting and prediction.",
)

# Useful while developing a local website. Lock this down before public hosting.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def startup_database_hardening() -> None:
    initialize_database_runtime()
    start_provisional_fit_worker()
    start_race_cache_daily_refresh_worker()


# ------------------------------ request models ------------------------------

class SpanshImportRequest(BaseModel):
    system_name: str = Field(..., min_length=1)
    body_name: str = Field(..., min_length=1)
    system_address: Optional[int] = None
    fetch_body_details: bool = True
    fit: bool = False
    use_heading: bool = False
    time_weighting: bool = False
    time_half_life_hours: float = 24.0
    include_unreviewed: bool = False


class ObservationCreate(BaseModel):
    observer_name: str = ""
    timestamp_utc: str
    lat: float
    lon: float
    observation: str = "elevation"
    elevation: Optional[float] = None
    heading: Optional[float] = None
    quality: str = "medium"
    note: str = ""
    review_status: str = "new"
    source: str = "api"

    @validator("lat")
    def check_lat(cls, value: float) -> float:
        if value < -90 or value > 90:
            raise ValueError("lat must be between -90 and 90")
        return value

    @validator("lon")
    def check_lon(cls, value: float) -> float:
        if value < -180 or value > 180:
            raise ValueError("lon must be between -180 and 180")
        return value

    @validator("heading")
    def check_heading(cls, value: Optional[float]) -> Optional[float]:
        if value is None:
            return value
        if value < 0 or value >= 360:
            raise ValueError("heading must be >= 0 and < 360")
        return value

    @validator("observation")
    def check_observation(cls, value: str) -> str:
        v = value.strip().lower()
        if v not in ALLOWED_OBSERVATIONS:
            raise ValueError("unsupported observation type")
        return v

    @validator("quality")
    def check_quality(cls, value: str) -> str:
        v = value.strip().lower()
        if v not in ALLOWED_QUALITY:
            raise ValueError("quality must be high, medium, or low")
        return v

    @validator("review_status")
    def check_review(cls, value: str) -> str:
        v = value.strip().lower()
        if v not in ALLOWED_REVIEW:
            raise ValueError("invalid review_status")
        return v


class ObservationPatch(BaseModel):
    observer_name: Optional[str] = None
    timestamp_utc: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    observation: Optional[str] = None
    elevation: Optional[float] = None
    heading: Optional[float] = None
    quality: Optional[str] = None
    note: Optional[str] = None
    review_status: Optional[str] = None


class ReviewStatusUpdate(BaseModel):
    review_status: str
    actor: str = "api-admin"

    @validator("review_status")
    def check_review(cls, value: str) -> str:
        v = value.strip().lower()
        if v not in ALLOWED_REVIEW:
            raise ValueError("invalid review_status")
        return v


class RefitRequest(BaseModel):
    use_heading: bool = False
    time_weighting: bool = False
    time_half_life_hours: float = 24.0
    include_unreviewed: bool = False
    force_refit: bool = False
    background: bool = False
    illumination_source_star_name: Optional[str] = None
    actor: str = "api-admin"


class PoiCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    lat: float
    lon: float
    description: str = ""
    is_public: bool = True
    review_status: str = "approved"
    submitter_name: str = ""
    source: str = ""
    source_id: str = ""
    source_url: str = ""
    source_label: str = ""
    actor: str = "website-admin"

    @validator("lat")
    def check_poi_lat(cls, value: float) -> float:
        if value < -90 or value > 90:
            raise ValueError("lat must be between -90 and 90")
        return value

    @validator("lon")
    def check_poi_lon(cls, value: float) -> float:
        if value < -180 or value > 180:
            raise ValueError("lon must be between -180 and 180")
        return value

    @validator("review_status")
    def check_poi_review_status(cls, value: str) -> str:
        v = value.strip().lower()
        if v not in ALLOWED_REVIEW and v != "hidden":
            raise ValueError("invalid POI review_status")
        return v




class RacingImportRequest(BaseModel):
    limit: int = Field(200, ge=1, le=500)
    import_missing_systems: bool = False
    review_status: str = "needs_check"
    make_public: bool = False
    actor: str = "website-admin"

    @validator("review_status")
    def check_racing_review_status(cls, value: str) -> str:
        v = value.strip().lower()
        if v not in ALLOWED_REVIEW and v != "hidden":
            raise ValueError("invalid review_status")
        return v


class PoiPatch(BaseModel):
    name: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    description: Optional[str] = None
    is_public: Optional[bool] = None
    review_status: Optional[str] = None
    submitter_name: Optional[str] = None
    source: Optional[str] = None
    source_id: Optional[str] = None
    source_url: Optional[str] = None
    source_label: Optional[str] = None
    actor: str = "website-admin"


class FeedbackCreate(BaseModel):
    submitter_name: str = Field(..., min_length=1, max_length=80)
    feedback_type: str = "bug"
    title: str = Field(..., min_length=3, max_length=160)
    message: str = Field(..., min_length=5, max_length=4000)
    context: str = Field("", max_length=240)

    @validator("feedback_type")
    def check_feedback_type(cls, value: str) -> str:
        v = value.strip().lower()
        if v not in ALLOWED_FEEDBACK_TYPES:
            raise ValueError("feedback_type must be bug or idea")
        return v

    @validator("submitter_name")
    def strip_submitter_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("submitter_name is required")
        return stripped

    @validator("title")
    def strip_feedback_title(cls, value: str) -> str:
        stripped = value.strip()
        if len(stripped) < 3:
            raise ValueError("title is too short")
        return stripped

    @validator("message")
    def strip_feedback_message(cls, value: str) -> str:
        stripped = value.strip()
        if len(stripped) < 5:
            raise ValueError("message is too short")
        return stripped

    @validator("context")
    def strip_feedback_context(cls, value: str) -> str:
        return value.strip()


class FeedbackPatch(BaseModel):
    status: Optional[str] = None
    internal_note: Optional[str] = Field(None, max_length=4000)
    actor: str = "website-admin"

    @validator("status")
    def check_feedback_status(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        v = value.strip().lower()
        if v not in ALLOWED_FEEDBACK_STATUS:
            raise ValueError("invalid feedback status")
        return v

    @validator("internal_note")
    def strip_feedback_note(cls, value: Optional[str]) -> Optional[str]:
        return None if value is None else value.strip()


# ------------------------------ DB helpers ------------------------------

def harden_connection(con: sqlite3.Connection) -> None:
    """Apply per-connection SQLite settings used by the website/API.

    WAL is enabled once at startup, but busy_timeout and foreign_keys are
    connection-local, so every connection gets them.
    """
    con.execute("PRAGMA foreign_keys = ON")
    con.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")


def initialize_database_runtime() -> None:
    """Create schema and enable WAL mode for safer concurrent reads/writes."""
    dbmod.init_db(DB_PATH)
    con = sqlite3.connect(DB_PATH, timeout=SQLITE_TIMEOUT_SECONDS)
    try:
        harden_connection(con)
        mode = con.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        con.execute("PRAGMA synchronous = NORMAL")
        con.execute("PRAGMA wal_autocheckpoint = 1000")
        ensure_runtime_migrations(con)
        con.commit()
        print(f"SQLite ready: journal_mode={mode}, busy_timeout={SQLITE_BUSY_TIMEOUT_MS}ms, db={DB_PATH}")
    finally:
        con.close()



def ensure_runtime_migrations(con: sqlite3.Connection) -> None:
    """Small additive migrations used by the website layer."""
    body_cols = {r[1] for r in con.execute("PRAGMA table_info(bodies)").fetchall()}
    if "tracked_for_prediction" not in body_cols:
        con.execute("ALTER TABLE bodies ADD COLUMN tracked_for_prediction INTEGER NOT NULL DEFAULT 0")
    con.execute("CREATE INDEX IF NOT EXISTS idx_bodies_tracked ON bodies(tracked_for_prediction)")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS body_pois (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            body_id INTEGER NOT NULL REFERENCES bodies(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            is_public INTEGER NOT NULL DEFAULT 1,
            review_status TEXT NOT NULL DEFAULT 'approved',
            submitter_name TEXT NOT NULL DEFAULT '',
            reviewed_at_utc TEXT,
            reviewed_by TEXT,
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            created_by TEXT,
            updated_by TEXT
        )
        """
    )
    poi_cols = {r[1] for r in con.execute("PRAGMA table_info(body_pois)").fetchall()}
    if "review_status" not in poi_cols:
        con.execute("ALTER TABLE body_pois ADD COLUMN review_status TEXT NOT NULL DEFAULT 'approved'")
    if "submitter_name" not in poi_cols:
        con.execute("ALTER TABLE body_pois ADD COLUMN submitter_name TEXT NOT NULL DEFAULT ''")
    if "reviewed_at_utc" not in poi_cols:
        con.execute("ALTER TABLE body_pois ADD COLUMN reviewed_at_utc TEXT")
    if "reviewed_by" not in poi_cols:
        con.execute("ALTER TABLE body_pois ADD COLUMN reviewed_by TEXT")
    if "source" not in poi_cols:
        con.execute("ALTER TABLE body_pois ADD COLUMN source TEXT NOT NULL DEFAULT ''")
    if "source_id" not in poi_cols:
        con.execute("ALTER TABLE body_pois ADD COLUMN source_id TEXT NOT NULL DEFAULT ''")
    if "source_url" not in poi_cols:
        con.execute("ALTER TABLE body_pois ADD COLUMN source_url TEXT NOT NULL DEFAULT ''")
    if "source_label" not in poi_cols:
        con.execute("ALTER TABLE body_pois ADD COLUMN source_label TEXT NOT NULL DEFAULT ''")
    con.execute("CREATE INDEX IF NOT EXISTS idx_body_pois_source ON body_pois(source, source_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_body_pois_body_public ON body_pois(body_id, is_public, review_status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_body_pois_name ON body_pois(name)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_body_pois_review ON body_pois(review_status)")
    obs_cols = {r[1] for r in con.execute("PRAGMA table_info(observations)").fetchall()}
    if "auto_review_status" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN auto_review_status TEXT")
    if "auto_review_reason" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN auto_review_reason TEXT")
    if "auto_review_model_id" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN auto_review_model_id INTEGER REFERENCES fits(id) ON DELETE SET NULL")
    if "auto_review_residual_altitude_deg" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN auto_review_residual_altitude_deg REAL")
    if "auto_review_threshold_deg" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN auto_review_threshold_deg REAL")
    if "auto_review_residual_heading_deg" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN auto_review_residual_heading_deg REAL")
    if "auto_review_heading_threshold_deg" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN auto_review_heading_threshold_deg REAL")
    if "auto_review_confidence_score" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN auto_review_confidence_score REAL")
    if "auto_reviewed_at_utc" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN auto_reviewed_at_utc TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_observations_auto_review ON observations(auto_review_status)")
    if "spacing_status" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_status TEXT")
    if "spacing_reason" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_reason TEXT")
    if "spacing_reference_observation_id" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_reference_observation_id INTEGER REFERENCES observations(id) ON DELETE SET NULL")
    if "spacing_reference_timestamp_utc" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_reference_timestamp_utc TEXT")
    if "spacing_period_source" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_period_source TEXT")
    if "spacing_period_seconds" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_period_seconds REAL")
    if "spacing_elapsed_seconds" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_elapsed_seconds REAL")
    if "spacing_elapsed_fraction" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_elapsed_fraction REAL")
    if "spacing_elapsed_degrees" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_elapsed_degrees REAL")
    if "spacing_target_fraction" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_target_fraction REAL")
    if "spacing_target_degrees" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_target_degrees REAL")
    if "spacing_recommended_wait_seconds" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_recommended_wait_seconds REAL")
    if "spacing_ideal_wait_seconds" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_ideal_wait_seconds REAL")
    if "spacing_next_recommended_utc" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_next_recommended_utc TEXT")
    if "spacing_checked_at_utc" not in obs_cols:
        con.execute("ALTER TABLE observations ADD COLUMN spacing_checked_at_utc TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_observations_spacing_status ON observations(spacing_status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_observations_body_spacing_time ON observations(body_id, target_type, review_status, timestamp_utc)")
    fit_cols = {r[1] for r in con.execute("PRAGMA table_info(fits)").fetchall()}
    if "fit_origin" not in fit_cols:
        con.execute("ALTER TABLE fits ADD COLUMN fit_origin TEXT NOT NULL DEFAULT 'manual'")
    if "auto_fit_reason" not in fit_cols:
        con.execute("ALTER TABLE fits ADD COLUMN auto_fit_reason TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_fits_origin ON fits(fit_origin)")
    if hasattr(dbmod, "ensure_illumination_columns"):
        dbmod.ensure_illumination_columns(con)
    if hasattr(dbmod, "ensure_fit_mode_columns"):
        dbmod.ensure_fit_mode_columns(con)
    con.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_created ON audit_log(created_at_utc DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_entity ON audit_log(entity_type, entity_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_actor ON audit_log(actor)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_action ON audit_log(action)")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS background_fit_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            body_id INTEGER NOT NULL REFERENCES bodies(id) ON DELETE CASCADE,
            fit_mode TEXT NOT NULL DEFAULT 'provisional',
            status TEXT NOT NULL DEFAULT 'queued',
            reason TEXT,
            requested_at_utc TEXT NOT NULL,
            started_at_utc TEXT,
            finished_at_utc TEXT,
            fit_id INTEGER REFERENCES fits(id) ON DELETE SET NULL,
            error TEXT
        )
        """
    )
    job_cols = {r[1] for r in con.execute("PRAGMA table_info(background_fit_jobs)").fetchall()}
    if "use_heading" not in job_cols:
        con.execute("ALTER TABLE background_fit_jobs ADD COLUMN use_heading INTEGER NOT NULL DEFAULT 0")
    if "time_weighting" not in job_cols:
        con.execute("ALTER TABLE background_fit_jobs ADD COLUMN time_weighting INTEGER NOT NULL DEFAULT 0")
    if "time_half_life_hours" not in job_cols:
        con.execute("ALTER TABLE background_fit_jobs ADD COLUMN time_half_life_hours REAL NOT NULL DEFAULT 24.0")
    if "include_unreviewed" not in job_cols:
        con.execute("ALTER TABLE background_fit_jobs ADD COLUMN include_unreviewed INTEGER NOT NULL DEFAULT 1")
    if "force_refit" not in job_cols:
        con.execute("ALTER TABLE background_fit_jobs ADD COLUMN force_refit INTEGER NOT NULL DEFAULT 0")
    if "requested_by" not in job_cols:
        con.execute("ALTER TABLE background_fit_jobs ADD COLUMN requested_by TEXT")
    for column in ("worker_token", "heartbeat_at_utc", "input_fingerprint"):
        if column not in job_cols:
            con.execute(f"ALTER TABLE background_fit_jobs ADD COLUMN {column} TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_background_fit_jobs_body_created ON background_fit_jobs(body_id, requested_at_utc DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_background_fit_jobs_status ON background_fit_jobs(status)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_background_fit_jobs_body_mode_status ON background_fit_jobs(body_id, fit_mode, status)")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS poi_transition_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            poi_id INTEGER NOT NULL,
            body_id INTEGER NOT NULL REFERENCES bodies(id) ON DELETE CASCADE,
            fit_id INTEGER NOT NULL REFERENCES fits(id) ON DELETE CASCADE,
            model_mode TEXT NOT NULL DEFAULT 'approved',
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            threshold_deg REAL NOT NULL DEFAULT 0.0,
            cache_version TEXT NOT NULL,
            window_start_utc TEXT NOT NULL,
            window_end_utc TEXT NOT NULL,
            checked_until_utc TEXT NOT NULL,
            requested_lookahead_hours REAL NOT NULL,
            max_extended_hours REAL NOT NULL,
            transitions_json TEXT NOT NULL,
            search_meta_json TEXT,
            created_at_utc TEXT NOT NULL,
            refreshed_at_utc TEXT NOT NULL
        )
        """
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_poi_transition_cache_lookup ON poi_transition_cache(poi_id, fit_id, model_mode, cache_version)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_poi_transition_cache_body_fit ON poi_transition_cache(body_id, fit_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_poi_transition_cache_checked ON poi_transition_cache(checked_until_utc)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_prediction_cache_created ON prediction_cache(created_at_utc)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_prediction_cache_fit_created ON prediction_cache(fit_id, created_at_utc)")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS feedback_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            submitter_name TEXT NOT NULL,
            feedback_type TEXT NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            context TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'new',
            internal_note TEXT NOT NULL DEFAULT '',
            created_at_utc TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            reviewed_at_utc TEXT,
            reviewed_by TEXT
        )
        """
    )
    feedback_cols = {r[1] for r in con.execute("PRAGMA table_info(feedback_entries)").fetchall()}
    if "context" not in feedback_cols:
        con.execute("ALTER TABLE feedback_entries ADD COLUMN context TEXT NOT NULL DEFAULT ''")
    if "internal_note" not in feedback_cols:
        con.execute("ALTER TABLE feedback_entries ADD COLUMN internal_note TEXT NOT NULL DEFAULT ''")
    if "reviewed_at_utc" not in feedback_cols:
        con.execute("ALTER TABLE feedback_entries ADD COLUMN reviewed_at_utc TEXT")
    if "reviewed_by" not in feedback_cols:
        con.execute("ALTER TABLE feedback_entries ADD COLUMN reviewed_by TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_feedback_entries_status_created ON feedback_entries(status, created_at_utc DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_feedback_entries_type_created ON feedback_entries(feedback_type, created_at_utc DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_feedback_entries_created ON feedback_entries(created_at_utc DESC)")
    if hasattr(dbmod, "dedupe_duplicate_bodies"):
        dbmod.dedupe_duplicate_bodies(con)
    if hasattr(dbmod, "dedupe_active_fits"):
        dbmod.dedupe_active_fits(con)
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_bodies_system_name_norm_unique ON bodies(system_id, lower(trim(name)))")


def connect() -> sqlite3.Connection:
    dbmod.init_db(DB_PATH)
    con = sqlite3.connect(DB_PATH, timeout=SQLITE_TIMEOUT_SECONDS)
    con.row_factory = sqlite3.Row
    harden_connection(con)
    return con




def begin_write_transaction(con: sqlite3.Connection) -> None:
    """Start an explicit write transaction with short retry/backoff.

    BEGIN IMMEDIATE reserves the single SQLite writer early. Combined with the
    process-local WRITE_LOCK this makes write behavior predictable and avoids
    partially interleaved write flows. The retry covers the case where an admin
    tool, backup, or another process briefly holds the database writer slot.
    """
    for attempt in range(DB_WRITE_RETRIES + 1):
        try:
            con.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "database is locked" not in msg and "database is busy" not in msg:
                raise
            if attempt >= DB_WRITE_RETRIES:
                raise
            time.sleep(DB_WRITE_RETRY_BASE_SECONDS * (2 ** attempt))


def connect_write() -> sqlite3.Connection:
    con = connect()
    begin_write_transaction(con)
    return con

def row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def fit_review_metadata(con: sqlite3.Connection, fit_id: int) -> Dict[str, Any]:
    rows = con.execute(
        """
        SELECT o.review_status, COUNT(*) AS c
          FROM fit_observations fo JOIN observations o ON o.id = fo.observation_id
         WHERE fo.fit_id = ? AND fo.used_in_fit = 1
         GROUP BY o.review_status
        """,
        (fit_id,),
    ).fetchall()
    counts = {str(r["review_status"]): int(r["c"]) for r in rows}
    unverified_count = sum(v for k, v in counts.items() if k != "approved")
    return {
        "fit_observation_status_counts": counts,
        "fit_unverified_observation_count": int(unverified_count),
        "fit_uses_unverified_data": bool(unverified_count > 0),
        "fit_data_note": "This model includes unreviewed observations. Treat it as provisional." if unverified_count > 0 else "This model uses approved observations only.",
    }


def is_sqlite_busy(exc: Exception) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("database is locked" in msg or "database is busy" in msg)


def http_error_from_exception(exc: Exception) -> HTTPException:
    # Keep error messages useful while local. Public deployment should hide internals.
    if is_sqlite_busy(exc):
        return HTTPException(
            status_code=503,
            detail="The database is busy right now. Please wait a few seconds and try again.",
        )
    return HTTPException(status_code=400, detail=str(exc))


def get_body_row_or_404(con: sqlite3.Connection, body_pk: int) -> sqlite3.Row:
    row = con.execute(
        """
        SELECT b.*, s.name AS system_name, s.system_address
          FROM bodies b JOIN systems s ON s.id = b.system_id
         WHERE b.id = ?
        """,
        (body_pk,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Body id not found: {body_pk}")
    return row


def get_system_row_or_404(con: sqlite3.Connection, system_id: int) -> sqlite3.Row:
    row = con.execute("SELECT * FROM systems WHERE id = ?", (system_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"System id not found: {system_id}")
    return row


def body_public_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = row_to_dict(row)
    # Keep the public object compact and readable.
    return {
        "id": d["id"],
        "system_id": d["system_id"],
        "system_name": d.get("system_name"),
        "system_address": d.get("system_address"),
        "body_id": d["body_id"],
        "body_id64": d["body_id64"],
        "name": d["name"],
        "body_type": d["body_type"],
        "subtype": d["subtype"],
        "parent_type": d["parent_type"],
        "parent_body_id": d["parent_body_id"],
        "parent_name": d["parent_name"],
        "illumination_source_star_name": d.get("illumination_source_star_name"),
        "is_landable": None if d["is_landable"] is None else bool(d["is_landable"]),
        "is_tidally_locked": None if d["is_tidally_locked"] is None else bool(d["is_tidally_locked"]),
        "radius_m": d["radius_m"],
        "gravity_ms2": d["gravity_ms2"],
        "distance_from_arrival_ls": d["distance_from_arrival_ls"],
        "rotation_period_s": d["rotation_period_s"],
        "orbital_period_s": d["orbital_period_s"],
        "semi_major_axis_m": d["semi_major_axis_m"],
        "eccentricity": d["eccentricity"],
        "orbital_inclination_deg": d["orbital_inclination_deg"],
        "periapsis_deg": d["periapsis_deg"],
        "mean_anomaly_deg": d["mean_anomaly_deg"],
        "ascending_node_deg": d["ascending_node_deg"],
        "axial_tilt_deg": d["axial_tilt_deg"],
        "tracked_for_prediction": bool(d.get("tracked_for_prediction", 0)),
        "observations": d.get("observations", 0),
        "approved": d.get("approved", 0),
        "unreviewed": d.get("unreviewed", 0),
        "active_fit_id": d.get("active_fit_id"),
        "active_fit_score": d.get("active_fit_score"),
        "provisional_fit_id": d.get("provisional_fit_id"),
        "provisional_fit_score": d.get("provisional_fit_score"),
    }


def observation_public_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = row_to_dict(row)
    out = {
        "id": d["id"],
        "system_id": d["system_id"],
        "system_name": d.get("system_name"),
        "body_id": d["body_id"],
        "body_name": d.get("body_name"),
        "observer_name": d["observer_name"],
        "timestamp_utc": d["timestamp_utc"],
        "lat": d["lat"],
        "lon": d["lon"],
        "observation": d["observation"],
        "elevation": d["elevation"],
        "heading": d["heading"],
        "quality": d["quality"],
        "note": d["note"],
        "source": d["source"],
        "review_status": d["review_status"],
        "created_at_utc": d["created_at_utc"],
        "updated_at_utc": d["updated_at_utc"],
    }
    # Optional fields returned by richer admin queries. Keeping them optional
    # makes older/simple SELECTs remain compatible.
    for key in (
        "approved_fit_id",
        "approved_altitude_error_deg",
        "approved_heading_error_deg",
        "approved_effective_weight",
        "provisional_fit_id",
        "provisional_altitude_error_deg",
        "provisional_heading_error_deg",
        "provisional_effective_weight",
        "auto_review_status",
        "auto_review_reason",
        "auto_review_model_id",
        "auto_review_residual_altitude_deg",
        "auto_review_threshold_deg",
        "auto_review_residual_heading_deg",
        "auto_review_heading_threshold_deg",
        "auto_review_confidence_score",
        "auto_reviewed_at_utc",
        "spacing_status",
        "spacing_reason",
        "spacing_reference_observation_id",
        "spacing_reference_timestamp_utc",
        "spacing_period_source",
        "spacing_period_seconds",
        "spacing_elapsed_seconds",
        "spacing_elapsed_fraction",
        "spacing_elapsed_degrees",
        "spacing_target_fraction",
        "spacing_target_degrees",
        "spacing_recommended_wait_seconds",
        "spacing_ideal_wait_seconds",
        "spacing_next_recommended_utc",
        "spacing_checked_at_utc",
        "body_non_rejected_observation_count",
    ):
        if key in d:
            out[key] = d.get(key)
    if "spacing_elapsed_fraction" in d and d.get("spacing_elapsed_fraction") is not None:
        out["spacing_elapsed_percent"] = float(d["spacing_elapsed_fraction"]) * 100.0
    if "spacing_target_fraction" in d and d.get("spacing_target_fraction") is not None:
        out["spacing_target_percent"] = float(d["spacing_target_fraction"]) * 100.0
    return out


def poi_public_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = row_to_dict(row)
    return {
        "id": d["id"],
        "body_id": d["body_id"],
        "body_name": d.get("body_name"),
        "system_id": d.get("system_id"),
        "system_name": d.get("system_name"),
        "name": d["name"],
        "lat": d["lat"],
        "lon": d["lon"],
        "description": d.get("description") or "",
        "is_public": bool(d.get("is_public", 1)),
        "review_status": d.get("review_status", "approved"),
        "submitter_name": d.get("submitter_name", ""),
        "reviewed_at_utc": d.get("reviewed_at_utc"),
        "reviewed_by": d.get("reviewed_by"),
        "source": d.get("source", ""),
        "source_id": d.get("source_id", ""),
        "source_url": d.get("source_url", ""),
        "source_label": d.get("source_label", ""),
        "created_at_utc": d.get("created_at_utc"),
        "updated_at_utc": d.get("updated_at_utc"),
        "created_by": d.get("created_by"),
        "updated_by": d.get("updated_by"),
    }


def feedback_public_dict(row: sqlite3.Row, include_internal: bool = True) -> Dict[str, Any]:
    d = row_to_dict(row)
    out = {
        "id": d["id"],
        "submitter_name": d.get("submitter_name", ""),
        "feedback_type": d.get("feedback_type", "bug"),
        "title": d.get("title", ""),
        "message": d.get("message", ""),
        "context": d.get("context", ""),
        "status": d.get("status", "new"),
        "created_at_utc": d.get("created_at_utc"),
        "updated_at_utc": d.get("updated_at_utc"),
    }
    if include_internal:
        out["internal_note"] = d.get("internal_note", "")
        out["reviewed_at_utc"] = d.get("reviewed_at_utc")
        out["reviewed_by"] = d.get("reviewed_by")
    return out


def get_feedback_row_or_404(con: sqlite3.Connection, feedback_id: int) -> sqlite3.Row:
    row = con.execute("SELECT * FROM feedback_entries WHERE id = ?", (feedback_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Feedback id not found: {feedback_id}")
    return row


def get_poi_row_or_404(con: sqlite3.Connection, poi_id: int) -> sqlite3.Row:
    row = con.execute(
        """
        SELECT p.*, b.name AS body_name, b.system_id, s.name AS system_name
          FROM body_pois p
          JOIN bodies b ON b.id = p.body_id
          JOIN systems s ON s.id = b.system_id
         WHERE p.id = ?
        """,
        (poi_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"POI id not found: {poi_id}")
    return row


def poi_transition_cache_lookup(
    con: sqlite3.Connection,
    poi_id: int,
    body_id: int,
    fit_id: int,
    model_mode: str,
    lat: float,
    lon: float,
    threshold_deg: float = 0.0,
) -> Optional[sqlite3.Row]:
    return con.execute(
        """
        SELECT *
          FROM poi_transition_cache
         WHERE poi_id = ?
           AND body_id = ?
           AND fit_id = ?
           AND model_mode = ?
           AND cache_version = ?
           AND ABS(lat - ?) < 0.000001
           AND ABS(lon - ?) < 0.000001
           AND ABS(threshold_deg - ?) < 0.000001
         ORDER BY refreshed_at_utc DESC, id DESC
         LIMIT 1
        """,
        (poi_id, body_id, fit_id, model_mode, POI_TRANSITION_CACHE_VERSION, lat, lon, threshold_deg),
    ).fetchone()


def serialize_transition_crossings(crossings: List[tuple[Any, str]]) -> str:
    return dbmod.json_dumps([
        {"time_utc": model.format_utc(t), "kind": str(kind)}
        for t, kind in crossings
    ])


def parse_transition_crossings(value: str) -> List[tuple[Any, str]]:
    try:
        rows = json.loads(value or "[]")
    except Exception:
        rows = []
    out = []
    for item in rows:
        try:
            kind = str(item.get("kind") or "").strip().lower()
            if kind not in {"rise", "set"}:
                continue
            out.append((model.parse_utc(str(item.get("time_utc"))), kind))
        except Exception:
            continue
    return model.unique_crossings(out)


def parse_cache_json(value: Optional[str]) -> Dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def cache_checked_until(row: sqlite3.Row) -> Any:
    return model.parse_utc(str(row["checked_until_utc"]))


def poi_transition_cache_is_usable(row: sqlite3.Row, target_dt: Any, prediction_hours: float, max_extended_hours: float) -> tuple[bool, str]:
    try:
        window_start = model.parse_utc(str(row["window_start_utc"]))
        checked_until = cache_checked_until(row)
    except Exception:
        return False, "bad_cache_timestamp"
    if target_dt < window_start:
        return False, "target_before_cache_window"
    requested_end = target_dt + timedelta(hours=float(prediction_hours))
    if checked_until < requested_end:
        return False, "cache_does_not_cover_requested_window"

    crossings = parse_transition_crossings(str(row["transitions_json"]))
    future_crossings = [
        (ct, kind)
        for ct, kind in crossings
        if (ct - target_dt).total_seconds() >= -1.0
    ]
    window_crossings = [
        (ct, kind)
        for ct, kind in future_crossings
        if ct <= requested_end + timedelta(seconds=1.0)
    ]
    needs_extended_context = len(window_crossings) == 0 or model.daylight_cycle_summary(window_crossings) is None
    if needs_extended_context:
        if len(future_crossings) >= 1 and model.daylight_cycle_summary(future_crossings) is not None:
            return True, "usable"
        # If the cache has no future crossings, it still proves continuous
        # day/night through checked_until.  Reuse it for the covered window and
        # let crossing_search_hours report the actual remaining checked span.
        return True, "usable"
    return True, "usable"


def poi_transition_cache_soft_refresh_reason(row: sqlite3.Row, target_dt: Any, prediction_hours: float) -> Optional[str]:
    try:
        window_end = model.parse_utc(str(row["window_end_utc"]))
        checked_until = cache_checked_until(row)
        refreshed_at = model.parse_utc(str(row["refreshed_at_utc"]))
    except Exception:
        return "bad_cache_timestamp"
    if POI_CACHE_MAX_AGE_HOURS > 0:
        age_hours = (model.parse_utc(dbmod.utc_now()) - refreshed_at).total_seconds() / 3600.0
        if age_hours > POI_CACHE_MAX_AGE_HOURS:
            return "soft_refresh_age"
    remaining_hours = (checked_until - target_dt).total_seconds() / 3600.0
    extended_cache = checked_until > window_end + timedelta(hours=1.0)
    if extended_cache:
        if remaining_hours < POI_CACHE_EXTENDED_REFRESH_MARGIN_HOURS:
            return "soft_refresh_extended_margin"
        return None
    soft_floor = max(float(prediction_hours), POI_CACHE_NORMAL_LOOKAHEAD_HOURS) + POI_CACHE_REFRESH_MARGIN_HOURS
    if remaining_hours < soft_floor:
        return "soft_refresh_margin"
    return None


def poi_transition_cache_needs_soft_refresh(row: sqlite3.Row, target_dt: Any, prediction_hours: float) -> bool:
    return poi_transition_cache_soft_refresh_reason(row, target_dt, prediction_hours) is not None


def build_poi_transition_cache_payload(
    fitted: model.FittedModel,
    target_dt: Any,
    lat: float,
    lon: float,
    prediction_hours: float,
    fallback_transitions: int,
    max_extended_hours: float,
) -> Dict[str, Any]:
    normal_lookahead = max(float(prediction_hours), POI_CACHE_NORMAL_LOOKAHEAD_HOURS) + POI_CACHE_PREFETCH_HOURS
    window_start = target_dt - timedelta(hours=POI_CACHE_PAST_MARGIN_HOURS)
    search_hours = normal_lookahead + POI_CACHE_PAST_MARGIN_HOURS
    # Extended coverage is requested relative to target_dt, but the cache scan
    # starts slightly before target_dt so near-present crossings remain useful.
    # Include that past margin or continuous-day/night POIs will refresh forever
    # because checked_until ends just short of target_dt + max_extended_hours.
    target_extended_hours = min(float(max_extended_hours), POI_CACHE_MAX_EXTENDED_HOURS)
    cache_max_extended = max(search_hours, target_extended_hours + POI_CACHE_PAST_MARGIN_HOURS)
    (
        _display_crossings,
        _window_crossings,
        cycle_crossings,
        crossing_search_hours,
        _crossings_extended,
        _cycle_search_extended,
        _daylight_summary_source,
        search_meta,
    ) = model.find_crossings_for_prediction(
        fitted,
        window_start,
        lat,
        lon,
        threshold=0.0,
        prediction_hours=search_hours,
        max_crossings=POI_CACHE_MAX_CROSSINGS,
        min_fallback_transitions=fallback_transitions,
        max_extended_hours=cache_max_extended,
    )
    window_end = window_start + timedelta(hours=search_hours)
    checked_until = window_start + timedelta(hours=crossing_search_hours)
    crossings = model.unique_crossings(cycle_crossings)
    return {
        "window_start_utc": model.format_utc(window_start),
        "window_end_utc": model.format_utc(window_end),
        "checked_until_utc": model.format_utc(checked_until),
        "requested_lookahead_hours": float(search_hours),
        "max_extended_hours": float(cache_max_extended),
        "transitions_json": serialize_transition_crossings(crossings),
        "search_meta_json": dbmod.json_dumps(search_meta),
        "crossing_count": int(len(crossings)),
    }


def store_poi_transition_cache(
    con: sqlite3.Connection,
    poi_id: int,
    body_id: int,
    fit_id: int,
    model_mode: str,
    lat: float,
    lon: float,
    payload: Dict[str, Any],
    threshold_deg: float = 0.0,
) -> sqlite3.Row:
    now = dbmod.utc_now()
    with WRITE_LOCK:
        begin_write_transaction(con)
        con.execute(
            """
            DELETE FROM poi_transition_cache
             WHERE poi_id = ? AND fit_id = ? AND model_mode = ? AND cache_version = ?
            """,
            (poi_id, fit_id, model_mode, POI_TRANSITION_CACHE_VERSION),
        )
        cur = con.execute(
            """
            INSERT INTO poi_transition_cache(
                poi_id, body_id, fit_id, model_mode, lat, lon, threshold_deg,
                cache_version, window_start_utc, window_end_utc, checked_until_utc,
                requested_lookahead_hours, max_extended_hours, transitions_json,
                search_meta_json, created_at_utc, refreshed_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                poi_id,
                body_id,
                fit_id,
                model_mode,
                lat,
                lon,
                threshold_deg,
                POI_TRANSITION_CACHE_VERSION,
                payload["window_start_utc"],
                payload["window_end_utc"],
                payload["checked_until_utc"],
                payload["requested_lookahead_hours"],
                payload["max_extended_hours"],
                payload["transitions_json"],
                payload.get("search_meta_json"),
                now,
                now,
            ),
        )
        con.commit()
    return con.execute("SELECT * FROM poi_transition_cache WHERE id = ?", (int(cur.lastrowid),)).fetchone()


def get_or_refresh_poi_transition_cache(
    con: sqlite3.Connection,
    poi_row: sqlite3.Row,
    fitted: model.FittedModel,
    fit_id: int,
    model_mode: str,
    target_dt: Any,
    prediction_hours: float,
    fallback_transitions: int,
    max_extended_hours: float,
    force_refresh: bool = False,
    refresh_reason_override: Optional[str] = None,
) -> tuple[Optional[List[tuple[Any, str]]], Optional[float], Optional[Dict[str, Any]], Dict[str, Any]]:
    if not POI_TRANSITION_CACHE_ENABLED:
        return None, None, None, {"status": "disabled", "enabled": False}

    poi_id = int(poi_row["id"])
    body_id = int(poi_row["body_id"])
    lat = float(poi_row["lat"])
    lon = float(poi_row["lon"])
    threshold_deg = 0.0
    row = poi_transition_cache_lookup(con, poi_id, body_id, int(fit_id), model_mode, lat, lon, threshold_deg)
    refresh_reason = "miss"
    if row is not None and not force_refresh:
        usable, reason = poi_transition_cache_is_usable(row, target_dt, prediction_hours, max_extended_hours)
        soft_reason = poi_transition_cache_soft_refresh_reason(row, target_dt, prediction_hours) if usable else None
        if usable and soft_reason is None:
            checked_until = cache_checked_until(row)
            return (
                parse_transition_crossings(str(row["transitions_json"])),
                max(float(prediction_hours), (checked_until - target_dt).total_seconds() / 3600.0),
                parse_cache_json(row["search_meta_json"]),
                {
                    "status": "hit",
                    "enabled": True,
                    "poi_id": poi_id,
                    "fit_id": int(fit_id),
                    "model_mode": model_mode,
                    "cache_version": POI_TRANSITION_CACHE_VERSION,
                    "window_start_utc": row["window_start_utc"],
                    "window_end_utc": row["window_end_utc"],
                    "checked_until_utc": row["checked_until_utc"],
                    "refreshed_at_utc": row["refreshed_at_utc"],
                    "crossing_count": len(parse_transition_crossings(str(row["transitions_json"]))),
                },
            )
        refresh_reason = soft_reason or reason
    elif row is not None:
        refresh_reason = refresh_reason_override or "force_refresh"

    payload = build_poi_transition_cache_payload(
        fitted,
        target_dt,
        lat,
        lon,
        prediction_hours,
        fallback_transitions,
        max_extended_hours,
    )
    row = store_poi_transition_cache(con, poi_id, body_id, int(fit_id), model_mode, lat, lon, payload, threshold_deg)
    checked_until = cache_checked_until(row)
    return (
        parse_transition_crossings(str(row["transitions_json"])),
        max(float(prediction_hours), (checked_until - target_dt).total_seconds() / 3600.0),
        parse_cache_json(row["search_meta_json"]),
        {
            "status": "refreshed" if refresh_reason != "miss" else "miss_refreshed",
            "enabled": True,
            "refresh_reason": refresh_reason,
            "poi_id": poi_id,
            "fit_id": int(fit_id),
            "model_mode": model_mode,
            "cache_version": POI_TRANSITION_CACHE_VERSION,
            "window_start_utc": row["window_start_utc"],
            "window_end_utc": row["window_end_utc"],
            "checked_until_utc": row["checked_until_utc"],
            "refreshed_at_utc": row["refreshed_at_utc"],
            "crossing_count": int(payload.get("crossing_count") or 0),
        },
    )


def insert_audit(con: sqlite3.Connection, entity_type: str, entity_id: int, action: str, old: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]], actor: str = "api") -> None:
    con.execute(
        "INSERT INTO audit_log(entity_type, entity_id, action, old_json, new_json, created_at_utc, actor) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (entity_type, entity_id, action, None if old is None else dbmod.json_dumps(old), None if new is None else dbmod.json_dumps(new), dbmod.utc_now(), actor),
    )


def automation_mode() -> str:
    mode = (AUTOMATION_MODE or "off").strip().lower()
    if mode not in {"off", "shadow", "candidate", "active"}:
        return "shadow"
    return mode


def automation_threshold_for_quality(quality: str, predicted_altitude: Optional[float]) -> float:
    q = (quality or "medium").strip().lower()
    if q == "high":
        threshold = 1.0
    elif q == "low":
        threshold = 3.0
    else:
        threshold = 2.0
    # Horizon observations are very sensitive to tiny time/location differences.
    if predicted_altitude is not None and abs(float(predicted_altitude)) < 3.0:
        threshold += 0.5
    return float(threshold)


def automation_heading_threshold_for_quality(quality: str, predicted_altitude: Optional[float]) -> float:
    q = (quality or "medium").strip().lower()
    if q == "high":
        threshold = 8.0
    elif q == "low":
        threshold = 20.0
    else:
        threshold = 12.0
    # Close to overhead, compass heading is less stable for a tiny pointing
    # change, so keep the rule conservative but still catch very large misses.
    if predicted_altitude is not None:
        abs_alt = abs(float(predicted_altitude))
        if abs_alt >= 85.0:
            threshold += 25.0
        elif abs_alt >= 75.0:
            threshold += 12.0
    return float(threshold)


def _target_altitude_from_observation_row(row: sqlite3.Row) -> Optional[float]:
    obs_type = str(row["observation"] or "").strip().lower()
    if obs_type in {"sunrise", "sunset", "horizon", "rise", "set"}:
        return 0.0
    if obs_type in {"elevation", "altitude", "sun_altitude", "alt"}:
        return None if row["elevation"] is None else float(row["elevation"])
    return None


def _duplicate_or_near_duplicate(con: sqlite3.Connection, obs_row: sqlite3.Row) -> Optional[int]:
    try:
        obs_dt = model.parse_utc(str(obs_row["timestamp_utc"]))
    except Exception:
        return None
    rows = con.execute(
        """
        SELECT id, timestamp_utc, lat, lon, elevation
          FROM observations
         WHERE body_id = ? AND id <> ? AND target_type = 'sun'
         ORDER BY created_at_utc DESC LIMIT 300
        """,
        (int(obs_row["body_id"]), int(obs_row["id"])),
    ).fetchall()
    for other in rows:
        try:
            other_dt = model.parse_utc(str(other["timestamp_utc"]))
        except Exception:
            continue
        dt_seconds = abs((obs_dt - other_dt).total_seconds())
        if dt_seconds > 180.0:
            continue
        if abs(float(obs_row["lat"]) - float(other["lat"])) > 0.002:
            continue
        if abs(float(obs_row["lon"]) - float(other["lon"])) > 0.002:
            continue
        a = obs_row["elevation"]
        b = other["elevation"]
        if a is not None and b is not None and abs(float(a) - float(b)) > 0.75:
            continue
        return int(other["id"])
    return None


def _positive_seconds(value: Any) -> Optional[float]:
    try:
        seconds = abs(float(value or 0.0))
    except Exception:
        return None
    if not (seconds > 0.0):
        return None
    return seconds


def _duration_text(seconds: Optional[float]) -> str:
    if seconds is None:
        return "unknown"
    seconds = max(0.0, float(seconds))
    hours = seconds / 3600.0
    if hours < 48.0:
        return f"{hours:.1f} h"
    return f"{hours / 24.0:.1f} d"


def observation_spacing_period_info(con: sqlite3.Connection, body_id: int) -> Dict[str, Any]:
    body = get_body_row_or_404(con, body_id)

    for mode in ("approved", "provisional"):
        try:
            _system, fitted, fit_id = dbmod.model_from_active_fit(con, body_id, fit_mode=mode)
            period_seconds = _positive_seconds(model.estimated_model_day_period_seconds(fitted))
        except Exception:
            period_seconds = None
            fit_id = None
        if period_seconds is not None:
            return {
                "period_source": f"{mode}_fit_day_period",
                "period_source_label": f"{mode} model day period",
                "period_seconds": period_seconds,
                "fit_id": fit_id,
            }

    rotation_seconds = _positive_seconds(body["rotation_period_s"])
    if rotation_seconds is not None:
        return {
            "period_source": "rotation_period",
            "period_source_label": "body rotation period",
            "period_seconds": rotation_seconds,
            "fit_id": None,
        }

    orbital_seconds = _positive_seconds(body["orbital_period_s"])
    if orbital_seconds is not None:
        return {
            "period_source": "orbital_period",
            "period_source_label": "orbital period",
            "period_seconds": orbital_seconds,
            "fit_id": None,
        }

    return {
        "period_source": "unknown",
        "period_source_label": "unknown",
        "period_seconds": None,
        "fit_id": None,
    }


def observation_spacing_recommendation(
    con: sqlite3.Connection,
    body_id: int,
    *,
    target_time_utc: Optional[str] = None,
    exclude_observation_id: Optional[int] = None,
) -> Dict[str, Any]:
    checked_at = dbmod.utc_now()
    try:
        target_dt = model.parse_utc(str(target_time_utc or checked_at))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Bad observation time for spacing recommendation: {exc}")

    period = observation_spacing_period_info(con, body_id)
    rows = con.execute(
        """
        SELECT id, timestamp_utc
          FROM observations
         WHERE body_id = ?
           AND target_type = 'sun'
           AND review_status <> 'rejected'
           AND (? IS NULL OR id <> ?)
         ORDER BY timestamp_utc DESC, id DESC
         LIMIT 1000
        """,
        (body_id, exclude_observation_id, exclude_observation_id),
    ).fetchall()

    parsed: List[Dict[str, Any]] = []
    for row in rows:
        try:
            parsed.append({"id": int(row["id"]), "timestamp_utc": str(row["timestamp_utc"]), "dt": model.parse_utc(str(row["timestamp_utc"]))})
        except Exception:
            continue

    base: Dict[str, Any] = {
        "body_id": int(body_id),
        "target_time_utc": model.format_utc(target_dt),
        "status": "unknown",
        "reason": "",
        "target_fraction": float(OBSERVATION_SPACING_TARGET_FRACTION),
        "target_percent": float(OBSERVATION_SPACING_TARGET_FRACTION * 100.0),
        "target_degrees": float(OBSERVATION_SPACING_TARGET_DEGREES),
        "minimum_wait_seconds": float(OBSERVATION_SPACING_MIN_WAIT_HOURS * 3600.0),
        "maximum_wait_seconds": float(OBSERVATION_SPACING_MAX_WAIT_HOURS * 3600.0),
        "period_source": period.get("period_source"),
        "period_source_label": period.get("period_source_label"),
        "period_seconds": period.get("period_seconds"),
        "period_fit_id": period.get("fit_id"),
        "reference_observation_id": None,
        "reference_timestamp_utc": None,
        "reference_direction": None,
        "elapsed_seconds": None,
        "elapsed_fraction": None,
        "elapsed_percent": None,
        "elapsed_degrees": None,
        "ideal_wait_seconds": None,
        "recommended_wait_seconds": None,
        "next_recommended_utc": None,
        "recommendation_clamped": None,
        "checked_at_utc": checked_at,
    }

    if not parsed:
        base["status"] = "first_observation"
        base["reason"] = "No previous non-rejected sun observation exists for this body; any well-measured observation is useful."
        return base

    previous = [item for item in parsed if item["dt"] <= target_dt]
    if previous:
        reference = max(previous, key=lambda item: (item["dt"], item["id"]))
        direction = "previous"
    else:
        reference = min(parsed, key=lambda item: (item["dt"], item["id"]))
        direction = "future"

    elapsed_seconds = abs((target_dt - reference["dt"]).total_seconds())
    base["reference_observation_id"] = int(reference["id"])
    base["reference_timestamp_utc"] = str(reference["timestamp_utc"])
    base["reference_direction"] = direction
    base["elapsed_seconds"] = float(elapsed_seconds)

    period_seconds = _positive_seconds(period.get("period_seconds"))
    if period_seconds is None:
        base["status"] = "unknown"
        base["reason"] = (
            f"Spacing could not be estimated because no day, rotation, or orbital period is available. "
            f"Nearest existing observation is #{reference['id']}."
        )
        return base

    ideal_wait_seconds = period_seconds * float(OBSERVATION_SPACING_TARGET_FRACTION)
    min_wait_seconds = float(OBSERVATION_SPACING_MIN_WAIT_HOURS * 3600.0)
    max_wait_seconds = max(min_wait_seconds, float(OBSERVATION_SPACING_MAX_WAIT_HOURS * 3600.0))
    recommended_wait_seconds = max(min_wait_seconds, ideal_wait_seconds)
    clamp: Optional[str] = None
    if recommended_wait_seconds > max_wait_seconds:
        recommended_wait_seconds = max_wait_seconds
        clamp = "maximum"
    elif recommended_wait_seconds > ideal_wait_seconds:
        clamp = "minimum"

    elapsed_fraction = elapsed_seconds / period_seconds
    elapsed_degrees = elapsed_fraction * 360.0
    next_dt = reference["dt"] + timedelta(seconds=recommended_wait_seconds)

    base.update({
        "elapsed_fraction": float(elapsed_fraction),
        "elapsed_percent": float(elapsed_fraction * 100.0),
        "elapsed_degrees": float(elapsed_degrees),
        "ideal_wait_seconds": float(ideal_wait_seconds),
        "recommended_wait_seconds": float(recommended_wait_seconds),
        "next_recommended_utc": model.format_utc(next_dt),
        "recommendation_clamped": clamp,
    })

    spacing_bits = (
        f"{elapsed_fraction * 100.0:.2f}% / {elapsed_degrees:.1f} deg of the {period['period_source_label']} "
        f"has passed; target is {OBSERVATION_SPACING_TARGET_FRACTION * 100.0:.1f}% / {OBSERVATION_SPACING_TARGET_DEGREES:.1f} deg."
    )
    if clamp == "maximum":
        clamp_note = (
            f" Ideal {OBSERVATION_SPACING_TARGET_FRACTION * 100.0:.1f}% spacing would be {_duration_text(ideal_wait_seconds)}, "
            f"but the recommendation is capped at {_duration_text(recommended_wait_seconds)} for practicality."
        )
    elif clamp == "minimum":
        clamp_note = f" Minimum practical spacing raises the wait to {_duration_text(recommended_wait_seconds)}."
    else:
        clamp_note = ""

    if elapsed_seconds + 1.0 >= recommended_wait_seconds:
        base["status"] = "ok"
        base["reason"] = f"Spacing looks useful. {spacing_bits}{clamp_note}"
    else:
        base["status"] = "too_early"
        if direction == "previous":
            base["reason"] = (
                f"Observation is close to previous observation #{reference['id']}. {spacing_bits} "
                f"Recommended after {model.format_utc(next_dt)}.{clamp_note}"
            )
        else:
            base["reason"] = (
                f"Observation timestamp is close to existing later observation #{reference['id']}. {spacing_bits}"
                f"{clamp_note}"
            )
    return base


def store_observation_spacing_decision(con: sqlite3.Connection, observation_id: int, decision: Dict[str, Any]) -> None:
    con.execute(
        """
        UPDATE observations
           SET spacing_status = ?,
               spacing_reason = ?,
               spacing_reference_observation_id = ?,
               spacing_reference_timestamp_utc = ?,
               spacing_period_source = ?,
               spacing_period_seconds = ?,
               spacing_elapsed_seconds = ?,
               spacing_elapsed_fraction = ?,
               spacing_elapsed_degrees = ?,
               spacing_target_fraction = ?,
               spacing_target_degrees = ?,
               spacing_recommended_wait_seconds = ?,
               spacing_ideal_wait_seconds = ?,
               spacing_next_recommended_utc = ?,
               spacing_checked_at_utc = ?
         WHERE id = ?
        """,
        (
            decision.get("status"),
            decision.get("reason"),
            decision.get("reference_observation_id"),
            decision.get("reference_timestamp_utc"),
            decision.get("period_source"),
            decision.get("period_seconds"),
            decision.get("elapsed_seconds"),
            decision.get("elapsed_fraction"),
            decision.get("elapsed_degrees"),
            decision.get("target_fraction"),
            decision.get("target_degrees"),
            decision.get("recommended_wait_seconds"),
            decision.get("ideal_wait_seconds"),
            decision.get("next_recommended_utc"),
            decision.get("checked_at_utc") or dbmod.utc_now(),
            int(observation_id),
        ),
    )


def calculate_and_store_observation_spacing(con: sqlite3.Connection, observation_id: int) -> Dict[str, Any]:
    row = con.execute("SELECT body_id, timestamp_utc FROM observations WHERE id = ?", (observation_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Observation not found")
    decision = observation_spacing_recommendation(
        con,
        int(row["body_id"]),
        target_time_utc=str(row["timestamp_utc"]),
        exclude_observation_id=int(observation_id),
    )
    store_observation_spacing_decision(con, observation_id, decision)
    return decision


def evaluate_observation_automation(
    con: sqlite3.Connection,
    observation_id: int,
    *,
    persist: bool = True,
    actor: str = "automation",
) -> Dict[str, Any]:
    """Calculate a conservative V0.208 automation recommendation.

    This function is intentionally shadow/candidate oriented.  It does not
    change review_status, even when the recommendation says an observation
    would be safe to approve.
    """
    row = con.execute(
        """
        SELECT o.*, s.name AS system_name, b.name AS body_name
          FROM observations o
          JOIN systems s ON s.id = o.system_id
          JOIN bodies b ON b.id = o.body_id
         WHERE o.id = ?
        """,
        (observation_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Observation not found")

    now = dbmod.utc_now()
    decision: Dict[str, Any] = {
        "observation_id": int(row["id"]),
        "body_id": int(row["body_id"]),
        "mode": automation_mode(),
        "auto_review_status": "blocked",
        "auto_review_reason": "Automation is disabled." if automation_mode() == "off" else "Not evaluated yet.",
        "auto_review_model_id": None,
        "auto_review_residual_altitude_deg": None,
        "auto_review_threshold_deg": None,
        "auto_review_residual_heading_deg": None,
        "auto_review_heading_threshold_deg": None,
        "auto_review_confidence_score": None,
        "auto_reviewed_at_utc": now,
    }

    if automation_mode() == "off":
        if persist:
            _store_observation_automation_decision(con, row, decision, actor)
        return decision

    target_alt = _target_altitude_from_observation_row(row)
    if target_alt is None:
        decision["auto_review_status"] = "blocked"
        decision["auto_review_reason"] = "Only sun elevation/horizon observations can be analysed automatically."
        if persist:
            _store_observation_automation_decision(con, row, decision, actor)
        return decision

    duplicate_id = _duplicate_or_near_duplicate(con, row)
    if duplicate_id is not None:
        decision["auto_review_status"] = "duplicate_or_near_duplicate"
        decision["auto_review_reason"] = f"Very similar observation already exists as #{duplicate_id}. Human review recommended."
        if persist:
            _store_observation_automation_decision(con, row, decision, actor)
        return decision

    try:
        _system, fitted, fit_id = dbmod.model_from_active_fit(con, int(row["body_id"]), fit_mode="approved")
    except Exception as exc:
        decision["auto_review_status"] = "blocked"
        decision["auto_review_reason"] = f"No active reviewed model is available for comparison: {exc}"
        if persist:
            _store_observation_automation_decision(con, row, decision, actor)
        return decision

    try:
        obs_dt = model.parse_utc(str(row["timestamp_utc"]))
        predicted_alt, predicted_heading = fitted.predict(obs_dt, float(row["lat"]), float(row["lon"]))
    except Exception as exc:
        decision["auto_review_status"] = "blocked"
        decision["auto_review_reason"] = f"Could not predict this observation: {exc}"
        decision["auto_review_model_id"] = int(fit_id)
        if persist:
            _store_observation_automation_decision(con, row, decision, actor)
        return decision

    residual = float(predicted_alt) - float(target_alt)
    threshold = automation_threshold_for_quality(str(row["quality"] or "medium"), predicted_alt)
    submitted_heading = None if row["heading"] is None else float(row["heading"]) % 360.0
    heading_residual = None
    heading_threshold = None
    abs_heading_residual = None
    if submitted_heading is not None:
        heading_residual = float(model.wrap180(float(predicted_heading) - submitted_heading))
        heading_threshold = automation_heading_threshold_for_quality(str(row["quality"] or "medium"), predicted_alt)
        abs_heading_residual = abs(heading_residual)
    confidence = model.model_confidence_dict(fitted, target_time=obs_dt, model_mode="approved", includes_unreviewed=False)
    confidence_score = float(confidence.get("score") or 0.0)
    sun_mode = str(confidence.get("sun_source_mode") or "")
    geometry_mode = str(confidence.get("sun_geometry_mode") or "")
    abs_residual = abs(residual)

    decision.update({
        "auto_review_model_id": int(fit_id),
        "auto_review_residual_altitude_deg": float(residual),
        "auto_review_threshold_deg": float(threshold),
        "auto_review_residual_heading_deg": None if heading_residual is None else float(heading_residual),
        "auto_review_heading_threshold_deg": None if heading_threshold is None else float(heading_threshold),
        "auto_review_confidence_score": confidence_score,
        "predicted_altitude_deg": float(predicted_alt),
        "submitted_altitude_deg": float(target_alt),
        "predicted_heading_deg": float(predicted_heading),
        "submitted_heading_deg": None if submitted_heading is None else float(submitted_heading),
        "confidence_level": confidence.get("level"),
        "sun_source_mode": sun_mode,
        "sun_geometry_mode": geometry_mode,
    })

    heading_ok = abs_heading_residual is None or (heading_threshold is not None and abs_heading_residual <= heading_threshold)
    heading_note = ""
    if abs_heading_residual is not None and heading_threshold is not None:
        heading_note = f" Heading residual {abs_heading_residual:.2f}° <= threshold {heading_threshold:.2f}°."

    if not heading_ok:
        decision["auto_review_status"] = "needs_check"
        if abs_residual <= threshold:
            decision["auto_review_reason"] = (
                f"Altitude residual {abs_residual:.2f}° is within threshold {threshold:.2f}°, "
                f"but heading residual {abs_heading_residual:.2f}° exceeds threshold {heading_threshold:.2f}° "
                f"against reviewed model #{fit_id}."
            )
        else:
            decision["auto_review_reason"] = (
                f"Altitude residual {abs_residual:.2f}° exceeds threshold {threshold:.2f}° and "
                f"heading residual {abs_heading_residual:.2f}° exceeds threshold {heading_threshold:.2f}° "
                f"against reviewed model #{fit_id}."
            )
    elif sun_mode == "fallback" or "fallback" in geometry_mode.lower():
        if abs_residual <= threshold:
            decision["auto_review_status"] = "auto_candidate"
            decision["auto_review_reason"] = (
                f"Residual {abs_residual:.2f}° is within threshold {threshold:.2f}°, "
                f"but sun-source geometry is fallback/uncertain. Reviewer confirmation recommended.{heading_note}"
            )
        else:
            decision["auto_review_status"] = "needs_check"
            decision["auto_review_reason"] = (
                f"Residual {abs_residual:.2f}° exceeds threshold {threshold:.2f}° and geometry is fallback/uncertain.{heading_note}"
            )
    elif confidence_score < 65.0:
        if abs_residual <= threshold:
            decision["auto_review_status"] = "auto_candidate"
            decision["auto_review_reason"] = (
                f"Residual {abs_residual:.2f}° is within threshold {threshold:.2f}°, "
                f"but model confidence is only {confidence_score:.0f}%. Reviewer confirmation recommended.{heading_note}"
            )
        else:
            decision["auto_review_status"] = "needs_check"
            decision["auto_review_reason"] = (
                f"Residual {abs_residual:.2f}° exceeds threshold {threshold:.2f}°; model confidence is {confidence_score:.0f}%.{heading_note}"
            )
    elif abs_residual <= threshold and confidence_score >= 85.0:
        decision["auto_review_status"] = "shadow_auto_approve"
        decision["auto_review_reason"] = (
            f"Would auto-approve in active mode: residual {abs_residual:.2f}° <= threshold {threshold:.2f}° "
            f"against high-confidence reviewed model #{fit_id} ({confidence_score:.0f}%).{heading_note}"
        )
    elif abs_residual <= threshold:
        decision["auto_review_status"] = "auto_candidate"
        decision["auto_review_reason"] = (
            f"Residual {abs_residual:.2f}° <= threshold {threshold:.2f}° against reviewed model #{fit_id}. "
            f"Model confidence {confidence_score:.0f}%; reviewer confirmation recommended.{heading_note}"
        )
    else:
        decision["auto_review_status"] = "needs_check"
        decision["auto_review_reason"] = (
            f"Residual {abs_residual:.2f}° exceeds threshold {threshold:.2f}° against reviewed model #{fit_id}.{heading_note}"
        )

    if persist:
        _store_observation_automation_decision(con, row, decision, actor)
    return decision


def _store_observation_automation_decision(
    con: sqlite3.Connection,
    old_row: sqlite3.Row,
    decision: Dict[str, Any],
    actor: str = "automation",
) -> None:
    con.execute(
        """
        UPDATE observations
           SET auto_review_status = ?,
               auto_review_reason = ?,
               auto_review_model_id = ?,
               auto_review_residual_altitude_deg = ?,
               auto_review_threshold_deg = ?,
               auto_review_residual_heading_deg = ?,
               auto_review_heading_threshold_deg = ?,
               auto_review_confidence_score = ?,
               auto_reviewed_at_utc = ?
         WHERE id = ?
        """,
        (
            decision.get("auto_review_status"),
            decision.get("auto_review_reason"),
            decision.get("auto_review_model_id"),
            decision.get("auto_review_residual_altitude_deg"),
            decision.get("auto_review_threshold_deg"),
            decision.get("auto_review_residual_heading_deg"),
            decision.get("auto_review_heading_threshold_deg"),
            decision.get("auto_review_confidence_score"),
            decision.get("auto_reviewed_at_utc") or dbmod.utc_now(),
            int(old_row["id"]),
        ),
    )
    insert_audit(
        con,
        "observation",
        int(old_row["id"]),
        "automation_shadow_review",
        {
            "review_status": old_row["review_status"],
            "auto_review_status": old_row["auto_review_status"] if "auto_review_status" in old_row.keys() else None,
        },
        decision,
        actor,
    )


def current_provisional_settings(con: sqlite3.Connection, body_id: int) -> Dict[str, Any]:
    """Reuse the latest requested/model settings for provisional fits."""
    pending = con.execute("""
        SELECT use_heading, time_weighting, time_half_life_hours
          FROM background_fit_jobs WHERE body_id = ? AND fit_mode = 'provisional'
           AND status IN ('queued', 'running') ORDER BY id DESC LIMIT 1
    """, (body_id,)).fetchone()
    if pending is not None:
        return {"use_heading": bool(pending["use_heading"]),
                "time_weighting": bool(pending["time_weighting"]),
                "time_half_life_hours": float(pending["time_half_life_hours"])}
    fit = con.execute(
        """
        SELECT use_heading, time_weighting
          FROM fits
         WHERE body_id = ? AND is_active = 1 AND fit_status = 'ok'
         ORDER BY id DESC LIMIT 1
        """,
        (body_id,),
    ).fetchone()
    return {
        "use_heading": bool(fit["use_heading"]) if fit else False,
        "time_weighting": bool(fit["time_weighting"]) if fit else False,
        "time_half_life_hours": 24.0,
    }


def provisional_fingerprint(con: sqlite3.Connection, body_id: int, settings: Optional[Dict[str, Any]] = None) -> str:
    if settings is None:
        settings = current_provisional_settings(con, body_id)
    return dbmod.observation_fingerprint_for_body(
        con,
        body_id,
        include_unreviewed=True,
        use_heading=bool(settings.get("use_heading", False)),
        time_weighting=bool(settings.get("time_weighting", False)),
        time_half_life_hours=float(settings.get("time_half_life_hours", 24.0)),
    )


def provisional_fit_ready(con: sqlite3.Connection, body_id: int, settings: Optional[Dict[str, Any]] = None) -> tuple[bool, Optional[sqlite3.Row], Optional[str]]:
    fp = provisional_fingerprint(con, body_id, settings)
    fit = con.execute(
        """
        SELECT * FROM fits
         WHERE body_id = ? AND fit_mode = 'provisional' AND is_active = 1 AND fit_status = 'ok'
         ORDER BY id DESC LIMIT 1
        """,
        (body_id,),
    ).fetchone()
    ready = bool(fit and fit["observation_fingerprint"] == fp)
    return ready, fit, fp


def pending_unreviewed_count(con: sqlite3.Connection, body_id: int) -> int:
    row = con.execute(
        """
        SELECT COUNT(*) AS c
          FROM observations
         WHERE body_id = ? AND review_status IN ('new','needs_check') AND target_type = 'sun'
        """,
        (body_id,),
    ).fetchone()
    return int(row["c"] if row else 0)


def approved_sun_observation_count(con: sqlite3.Connection, body_id: int) -> int:
    row = con.execute(
        """
        SELECT COUNT(*) AS c
          FROM observations
         WHERE body_id = ? AND review_status = 'approved' AND target_type = 'sun'
        """,
        (body_id,),
    ).fetchone()
    return int(row["c"] if row else 0)


def create_background_job_row(
    con: sqlite3.Connection,
    body_id: int,
    reason: str,
    *,
    fit_mode: str = "provisional",
    use_heading: bool = False,
    time_weighting: bool = False,
    time_half_life_hours: float = 24.0,
    include_unreviewed: bool = True,
    force_refit: bool = False,
    actor: str = "api",
    input_fingerprint: Optional[str] = None,
) -> int:
    """Create a background fit job row and audit it.

    Jobs are used for slow fits on low-power hosts such as Raspberry Pi. The
    HTTP request returns quickly and the single background worker does the fit.
    """
    fit_mode = "provisional" if include_unreviewed else "approved"
    now = dbmod.utc_now()
    cur = con.execute(
        """
        INSERT INTO background_fit_jobs(
            body_id, fit_mode, status, reason, requested_at_utc,
            use_heading, time_weighting, time_half_life_hours,
            include_unreviewed, force_refit, requested_by, input_fingerprint
        ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (body_id, fit_mode, reason, now, int(use_heading), int(time_weighting),
         float(time_half_life_hours), int(include_unreviewed), int(force_refit), actor, input_fingerprint),
    )
    job_id = int(cur.lastrowid)
    insert_audit(con, "background_fit_job", job_id, "queue_fit", None, {
        "body_id": body_id, "reason": reason, "fit_mode": fit_mode,
        "use_heading": bool(use_heading), "time_weighting": bool(time_weighting),
        "time_half_life_hours": float(time_half_life_hours),
        "include_unreviewed": bool(include_unreviewed), "force_refit": bool(force_refit),
    }, actor)
    return job_id


def update_background_job(job_id: int, status: str, fit_id: Optional[int] = None, error: Optional[str] = None, *, worker_token: str) -> None:
    with WRITE_LOCK:
        con = connect_write()
        try:
            parts = ["status = ?"]
            params: List[Any] = [status]
            parts.extend(["finished_at_utc = ?", "heartbeat_at_utc = ?", "worker_token = NULL"])
            params.extend([dbmod.utc_now(), dbmod.utc_now()])
            if fit_id is not None:
                parts.append("fit_id = ?")
                params.append(fit_id)
            if error is not None:
                parts.append("error = ?")
                params.append(error[:2000])
            params.extend([job_id, worker_token])
            con.execute(f"UPDATE background_fit_jobs SET {', '.join(parts)} WHERE id = ? AND status = 'running' AND worker_token = ?", params)
            con.commit()
        finally:
            con.close()


def background_fit_input_fingerprint(con: sqlite3.Connection, body: sqlite3.Row,
                                     include_unreviewed: bool, use_heading: bool,
                                     time_weighting: bool, time_half_life_hours: float) -> str:
    return dbmod.observation_fingerprint_for_body(
        con, int(body["id"]), include_unreviewed, use_heading, time_weighting, time_half_life_hours,
    ) + ":" + str(body["illumination_source_star_name"] or "") + ":" + str(body["updated_at_utc"])


def enqueue_fit_job(
    body_id: int,
    *,
    include_unreviewed: bool,
    use_heading: bool = False,
    time_weighting: bool = False,
    time_half_life_hours: float = 24.0,
    force_refit: bool = False,
    reason: str = "manual_refit",
    actor: str = "api",
) -> Dict[str, Any]:
    """Persist and coalesce fit requests across all API processes."""
    fit_mode = "provisional" if include_unreviewed else "approved"
    with WRITE_LOCK:
        con = connect_write()
        try:
            body = get_body_row_or_404(con, body_id)
            fingerprint = background_fit_input_fingerprint(
                con, body, include_unreviewed, use_heading, time_weighting, time_half_life_hours,
            )
            queued = con.execute("SELECT * FROM background_fit_jobs WHERE body_id = ? AND fit_mode = ? AND status = 'queued' ORDER BY id DESC LIMIT 1", (body_id, fit_mode)).fetchone()
            running = con.execute("SELECT * FROM background_fit_jobs WHERE body_id = ? AND fit_mode = ? AND status = 'running' ORDER BY id DESC LIMIT 1", (body_id, fit_mode)).fetchone()
            if queued is not None:
                job_id = int(queued["id"])
                if reason != "auto_prepare_on_status_check":
                    con.execute("""
                        UPDATE background_fit_jobs SET use_heading = ?, time_weighting = ?,
                            time_half_life_hours = ?, force_refit = ?, input_fingerprint = ?,
                            reason = ?, requested_by = ? WHERE id = ?
                    """, (int(use_heading), int(time_weighting), float(time_half_life_hours),
                          int(force_refit or queued["force_refit"]), fingerprint, reason, actor, job_id))
                con.commit()
                FIT_JOB_WAKEUP.set()
                return {"queued": False, "reason": "already_queued", "body_id": body_id,
                        "fit_mode": fit_mode, "job_id": job_id, "job_state": "queued",
                        "rerun_requested": running is not None}
            same_running_inputs = running is not None and (
                running["input_fingerprint"] == fingerprint
                and bool(running["use_heading"]) == bool(use_heading)
                and bool(running["time_weighting"]) == bool(time_weighting)
                and float(running["time_half_life_hours"]) == float(time_half_life_hours)
            )
            if same_running_inputs and not force_refit:
                con.commit()
                return {"queued": False, "reason": "already_queued", "body_id": body_id,
                        "fit_mode": fit_mode, "job_id": int(running["id"]),
                        "job_state": "running", "rerun_requested": False}
            job_id = create_background_job_row(
                con, body_id, reason, fit_mode=fit_mode, use_heading=use_heading,
                time_weighting=time_weighting, time_half_life_hours=time_half_life_hours,
                include_unreviewed=include_unreviewed, force_refit=force_refit,
                actor=actor, input_fingerprint=fingerprint,
            )
            con.commit()
        finally:
            con.close()
    FIT_JOB_WAKEUP.set()
    return {"queued": True, "reason": reason, "body_id": body_id,
            "fit_mode": fit_mode, "job_id": job_id, "rerun_requested": running is not None}


def enqueue_provisional_fit(body_id: int, reason: str = "observation_submitted") -> Dict[str, Any]:
    """Queue a background provisional fit if the current one is missing/outdated."""
    con = connect()
    try:
        get_body_row_or_404(con, body_id)
        pending = pending_unreviewed_count(con, body_id)
        settings = current_provisional_settings(con, body_id)
        ready, fit, fp = provisional_fit_ready(con, body_id, settings)
    finally:
        con.close()

    if pending <= 0:
        return {"queued": False, "reason": "no_pending_observations", "ready": ready, "fit_id": None if fit is None else int(fit["id"])}
    if ready:
        return {"queued": False, "reason": "already_ready", "ready": True, "fit_id": int(fit["id"])}

    return enqueue_fit_job(
        body_id,
        include_unreviewed=True,
        use_heading=bool(settings.get("use_heading", False)),
        time_weighting=bool(settings.get("time_weighting", False)),
        time_half_life_hours=float(settings.get("time_half_life_hours", 24.0)),
        force_refit=False,
        reason=reason,
        actor="api",
    )


def enqueue_approved_refit_after_approval(body_id: int, actor: str = "api-admin") -> Dict[str, Any]:
    if not AUTO_REFIT_APPROVED_ON_APPROVAL:
        return {"queued": False, "reason": "disabled", "body_id": body_id, "fit_mode": "approved"}
    con = connect()
    try:
        get_body_row_or_404(con, body_id)
        approved_count = approved_sun_observation_count(con, body_id)
    finally:
        con.close()

    if approved_count < AUTO_REFIT_APPROVED_MIN_OBSERVATIONS:
        return {
            "queued": False,
            "reason": "not_enough_approved_observations",
            "body_id": body_id,
            "fit_mode": "approved",
            "approved_observations": approved_count,
            "minimum_observations": AUTO_REFIT_APPROVED_MIN_OBSERVATIONS,
        }

    result = enqueue_fit_job(
        body_id,
        include_unreviewed=False,
        use_heading=AUTO_REFIT_APPROVED_USE_HEADING,
        time_weighting=AUTO_REFIT_APPROVED_TIME_WEIGHTING,
        time_half_life_hours=24.0,
        force_refit=True,
        reason="observation_approved",
        actor=actor or "api-admin",
    )
    result["approved_observations"] = approved_count
    result["use_heading"] = AUTO_REFIT_APPROVED_USE_HEADING
    result["time_weighting"] = AUTO_REFIT_APPROVED_TIME_WEIGHTING
    return result


def load_background_job(job_id: int) -> Dict[str, Any]:
    con = connect()
    try:
        row = con.execute(
            """
            SELECT j.*, b.name AS body_name, s.name AS system_name
              FROM background_fit_jobs j
              JOIN bodies b ON b.id = j.body_id
              JOIN systems s ON s.id = b.system_id
             WHERE j.id = ?
            """,
            (job_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Background fit job not found: {job_id}")
        return row_to_dict(row)
    finally:
        con.close()


def claim_background_fit_job() -> Optional[Dict[str, Any]]:
    """Atomically recover abandoned requests and claim one job across processes."""
    with WRITE_LOCK:
        con = connect_write()
        try:
            now = dbmod.utc_now()
            cutoff = model.format_utc(model.parse_utc(now) - timedelta(seconds=FIT_JOB_LEASE_SECONDS))
            con.execute("""
                UPDATE background_fit_jobs
                   SET status = 'queued', worker_token = NULL, started_at_utc = NULL,
                       heartbeat_at_utc = NULL
                 WHERE status = 'running'
                   AND COALESCE(heartbeat_at_utc, started_at_utc, requested_at_utc) < ?
            """, (cutoff,))
            # Old requests must not replace models produced by newer requests.
            con.execute("""
                UPDATE background_fit_jobs AS old
                   SET status = 'superseded', finished_at_utc = ?,
                       error = 'Replaced by a newer fit request.'
                 WHERE old.status = 'queued' AND EXISTS (
                     SELECT 1 FROM background_fit_jobs newer
                      WHERE newer.body_id = old.body_id AND newer.fit_mode = old.fit_mode
                        AND newer.id > old.id AND newer.status IN ('queued', 'done')
                 )
            """, (now,))
            running = con.execute("SELECT 1 FROM background_fit_jobs WHERE status = 'running' LIMIT 1").fetchone()
            if running:
                con.commit()
                return None
            row = con.execute("""
                SELECT j.*, b.name AS body_name, s.name AS system_name
                  FROM background_fit_jobs j
                  JOIN bodies b ON b.id = j.body_id
                  JOIN systems s ON s.id = b.system_id
                 WHERE j.status = 'queued' ORDER BY j.id LIMIT 1
            """).fetchone()
            if row is None:
                con.commit()
                return None
            token = uuid.uuid4().hex
            fingerprint = background_fit_input_fingerprint(
                con, get_body_row_or_404(con, int(row["body_id"])),
                bool(row["include_unreviewed"]), bool(row["use_heading"]),
                bool(row["time_weighting"]), float(row["time_half_life_hours"]),
            )
            con.execute("""
                UPDATE background_fit_jobs SET status = 'running', started_at_utc = ?,
                    heartbeat_at_utc = ?, worker_token = ?, input_fingerprint = ?, error = NULL
                 WHERE id = ? AND status = 'queued'
            """, (now, now, token, fingerprint, row["id"]))
            con.commit()
            job = row_to_dict(row)
            job.update(status="running", started_at_utc=now, heartbeat_at_utc=now, worker_token=token, input_fingerprint=fingerprint)
            return job
        finally:
            con.close()


def heartbeat_background_fit_job(job_id: int, worker_token: str) -> bool:
    with WRITE_LOCK:
        con = connect_write()
        try:
            cur = con.execute("""
                UPDATE background_fit_jobs SET heartbeat_at_utc = ?
                 WHERE id = ? AND status = 'running' AND worker_token = ?
            """, (dbmod.utc_now(), job_id, worker_token))
            con.commit()
            return cur.rowcount == 1
        finally:
            con.close()


def run_background_fit_job(job: Dict[str, Any]) -> None:
    job_id, token = int(job["id"]), str(job["worker_token"])
    stopped = threading.Event()

    def heartbeat() -> None:
        while not stopped.wait(FIT_JOB_HEARTBEAT_SECONDS):
            try:
                if not heartbeat_background_fit_job(job_id, token):
                    return
            except Exception as exc:
                print(f"Fit job {job_id} heartbeat failed: {exc}")

    pulse = threading.Thread(target=heartbeat, name=f"fit-job-{job_id}-heartbeat", daemon=True)
    pulse.start()
    try:
        try:
            fit_id = dbmod.fit_body(
                DB_PATH, str(job["system_name"]), str(job["body_name"]),
                bool(job.get("use_heading")), bool(job.get("time_weighting")),
                float(job.get("time_half_life_hours") or 24.0),
                include_unreviewed=bool(job.get("include_unreviewed")),
                force_refit=bool(job.get("force_refit")),
                background_job_id=job_id,
                background_worker_token=token,
            )
        except Exception as exc:
            update_background_job(job_id, "failed", error=str(exc), worker_token=token)
        else:
            update_background_job(job_id, "done", fit_id=int(fit_id), worker_token=token)
    finally:
        stopped.set()
        pulse.join()


def provisional_fit_worker() -> None:
    while True:
        try:
            job = claim_background_fit_job()
            if job is not None:
                run_background_fit_job(job)
                continue
        except Exception as exc:
            # A temporary database error must not permanently stop the queue.
            print(f"Background fit worker failed: {exc}")
        FIT_JOB_WAKEUP.wait(1.0)
        FIT_JOB_WAKEUP.clear()


def start_provisional_fit_worker() -> None:
    global PROVISIONAL_WORKER_THREAD
    with PROVISIONAL_JOB_LOCK:
        if PROVISIONAL_WORKER_THREAD is not None and PROVISIONAL_WORKER_THREAD.is_alive():
            return
        PROVISIONAL_WORKER_THREAD = threading.Thread(target=provisional_fit_worker, name="provisional-fit-worker", daemon=True)
        PROVISIONAL_WORKER_THREAD.start()


def schema_meta_get(con: sqlite3.Connection, key: str) -> Optional[str]:
    row = con.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def schema_meta_set(con: sqlite3.Connection, key: str, value: Any) -> None:
    con.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)", (key, str(value)))


def list_approved_public_race_pois(con: sqlite3.Connection, limit: int) -> List[sqlite3.Row]:
    return con.execute(
        """
        SELECT p.*, p.name AS poi_name, b.name AS body_name, s.name AS system_name
          FROM body_pois p
          JOIN bodies b ON b.id = p.body_id
          JOIN systems s ON s.id = b.system_id
         WHERE p.is_public = 1
           AND p.review_status = 'approved'
           AND COALESCE(p.source_id, '') <> ''
           AND (
                p.source = 'razz_racing_api'
                OR lower(COALESCE(p.source_label, '')) LIKE '%razz%'
                OR lower(COALESCE(p.source, '')) LIKE '%racing%'
           )
           AND EXISTS (
                SELECT 1
                  FROM fits f
                 WHERE f.body_id = p.body_id
                   AND f.fit_mode = 'approved'
                   AND f.fit_status = 'ok'
                   AND f.is_active = 1
           )
         ORDER BY lower(p.source_id), lower(p.name), p.id
         LIMIT ?
        """,
        (int(limit),),
    ).fetchall()


def cache_refreshed_date_utc(row: Optional[sqlite3.Row]) -> Optional[str]:
    if row is None:
        return None
    try:
        return model.parse_utc(str(row["refreshed_at_utc"])).date().isoformat()
    except Exception:
        return None


def refresh_approved_race_poi_caches(*, force: bool = False, actor: str = "race-cache-daily") -> Dict[str, Any]:
    now_dt = model.parse_utc(dbmod.utc_now())
    today = now_dt.date().isoformat()
    started_at = model.format_utc(now_dt)
    max_per_run = int(RACE_CACHE_DAILY_REFRESH_MAX_PER_RUN)

    with RACE_CACHE_REFRESH_LOCK:
        con = connect()
        try:
            last_day = schema_meta_get(con, "race_cache_daily_refresh_date_utc")
            if not force and last_day == today:
                return {
                    "status": "skipped",
                    "reason": "already_refreshed_today",
                    "date_utc": today,
                    "last_refresh_date_utc": last_day,
                }
            if not force and int(now_dt.hour) < int(RACE_CACHE_DAILY_REFRESH_UTC_HOUR):
                return {
                    "status": "waiting",
                    "reason": "before_configured_utc_hour",
                    "date_utc": today,
                    "refresh_utc_hour": int(RACE_CACHE_DAILY_REFRESH_UTC_HOUR),
                }
            begin_write_transaction(con)
            schema_meta_set(con, "race_cache_daily_refresh_started_at_utc", started_at)
            schema_meta_set(con, "race_cache_daily_refresh_status", "running")
            con.commit()
        finally:
            con.close()

        auto_import_summary: Dict[str, Any] = {
            "status": "disabled",
            "enabled": bool(RAZZ_AUTO_IMPORT_ENABLED),
            "date_utc": today,
        }
        if RAZZ_AUTO_IMPORT_ENABLED:
            auto_started_at = dbmod.utc_now()
            auto_import_summary = {
                "status": "running",
                "enabled": True,
                "date_utc": today,
                "started_at_utc": auto_started_at,
                "limit": int(RAZZ_AUTO_IMPORT_LIMIT),
                "import_missing_systems": bool(RAZZ_AUTO_IMPORT_MISSING_SYSTEMS),
            }
            try:
                import_result = import_razz_racing_pois(
                    limit=int(RAZZ_AUTO_IMPORT_LIMIT),
                    import_missing_systems=bool(RAZZ_AUTO_IMPORT_MISSING_SYSTEMS),
                    review_status="approved",
                    make_public=True,
                    actor=actor,
                )
                auto_import_summary.update(import_result)
                auto_import_summary["status"] = "done"
                for list_key in ("imported", "skipped"):
                    rows = list(auto_import_summary.pop(list_key, []) or [])
                    auto_import_summary[f"{list_key}_sample"] = rows[:20]
                    auto_import_summary[f"{list_key}_sample_truncated"] = len(rows) > 20
            except Exception as exc:
                auto_import_summary["status"] = "failed"
                auto_import_summary["error"] = str(exc)[:500]
            auto_import_summary["finished_at_utc"] = dbmod.utc_now()
            con = connect()
            try:
                begin_write_transaction(con)
                schema_meta_set(con, "razz_auto_import_date_utc", today)
                schema_meta_set(con, "razz_auto_import_finished_at_utc", auto_import_summary["finished_at_utc"])
                schema_meta_set(con, "razz_auto_import_status", auto_import_summary["status"])
                schema_meta_set(con, "razz_auto_import_summary_json", dbmod.json_dumps(auto_import_summary))
                con.commit()
            finally:
                con.close()

        con = connect()
        refreshed = 0
        already_today = 0
        no_model = 0
        error_count = 0
        errors: List[Dict[str, Any]] = []
        truncated = False
        total_races = 0
        processed = 0
        try:
            race_rows = list_approved_public_race_pois(con, max_per_run + 1)
            total_races = len(race_rows)
            for race_row in race_rows:
                if processed >= max_per_run:
                    truncated = True
                    break
                try:
                    _system, fitted, fit_id = dbmod.model_from_active_fit(con, int(race_row["body_id"]), fit_mode="approved")
                    existing = poi_transition_cache_lookup(
                        con,
                        int(race_row["id"]),
                        int(race_row["body_id"]),
                        int(fit_id),
                        "approved",
                        float(race_row["lat"]),
                        float(race_row["lon"]),
                        0.0,
                    )
                    if cache_refreshed_date_utc(existing) == today:
                        already_today += 1
                        continue
                    processed += 1
                    get_or_refresh_poi_transition_cache(
                        con,
                        race_row,
                        fitted,
                        int(fit_id),
                        "approved",
                        now_dt,
                        POI_CACHE_NORMAL_LOOKAHEAD_HOURS,
                        model.DEFAULT_MIN_FALLBACK_TRANSITIONS,
                        POI_CACHE_MAX_EXTENDED_HOURS,
                        force_refresh=True,
                        refresh_reason_override="daily_race_cache_refresh",
                    )
                    refreshed += 1
                except Exception as exc:
                    try:
                        if con.in_transaction:
                            con.rollback()
                    except Exception:
                        pass
                    processed += 1
                    message = str(exc)
                    if "No active approved fit" in message or "No active" in message:
                        no_model += 1
                    else:
                        error_count += 1
                        if len(errors) < 20:
                            errors.append({
                                "poi_id": int(race_row["id"]),
                                "race_key": str(race_row["source_id"] or ""),
                                "error": message[:500],
                            })
        finally:
            con.close()

        finished_at = dbmod.utc_now()
        summary = {
            "status": "done",
            "date_utc": today,
            "started_at_utc": started_at,
            "finished_at_utc": finished_at,
            "total_races_seen": int(total_races),
            "max_per_run": int(max_per_run),
            "processed": int(processed),
            "refreshed": int(refreshed),
            "already_today": int(already_today),
            "no_approved_model": int(no_model),
            "error_count": int(error_count),
            "errors": errors,
            "truncated": bool(truncated),
            "actor": actor,
            "auto_import": auto_import_summary,
        }
        con = connect()
        try:
            begin_write_transaction(con)
            schema_meta_set(con, "race_cache_daily_refresh_date_utc", today)
            schema_meta_set(con, "race_cache_daily_refresh_finished_at_utc", finished_at)
            schema_meta_set(con, "race_cache_daily_refresh_status", "done")
            schema_meta_set(con, "race_cache_daily_refresh_summary_json", dbmod.json_dumps(summary))
            con.commit()
        finally:
            con.close()
        return summary


def race_cache_daily_refresh_worker() -> None:
    while True:
        try:
            refresh_approved_race_poi_caches(force=False)
        except Exception:
            pass
        time.sleep(15 * 60)


def start_race_cache_daily_refresh_worker() -> None:
    global RACE_CACHE_REFRESH_WORKER_STARTED
    if not RACE_CACHE_DAILY_REFRESH_ENABLED:
        return
    with RACE_CACHE_REFRESH_LOCK:
        if RACE_CACHE_REFRESH_WORKER_STARTED:
            return
        t = threading.Thread(target=race_cache_daily_refresh_worker, name="race-cache-daily-refresh", daemon=True)
        t.start()
        RACE_CACHE_REFRESH_WORKER_STARTED = True


# ------------------------------ endpoints ------------------------------

@app.get("/")
def root() -> Dict[str, Any]:
    return {
        "name": "Elite Dangerous Day/Night Calculator API",
        "version": "0.227",
        "db_path": DB_PATH,
        "docs": "/docs",
    }


@app.get("/health")
def health() -> Dict[str, Any]:
    con = connect()
    try:
        systems = con.execute("SELECT COUNT(*) AS c FROM systems").fetchone()["c"]
        bodies = con.execute("SELECT COUNT(*) AS c FROM bodies").fetchone()["c"]
        observations = con.execute("SELECT COUNT(*) AS c FROM observations").fetchone()["c"]
        fits = con.execute("SELECT COUNT(*) AS c FROM fits").fetchone()["c"]
    finally:
        con.close()
    return {
        "ok": True,
        "db_path": DB_PATH,
        "sqlite_timeout_seconds": SQLITE_TIMEOUT_SECONDS,
        "systems": systems,
        "bodies": bodies,
        "observations": observations,
        "fits": fits,
    }


@app.get("/api/summary")
def summary() -> Dict[str, Any]:
    con = connect()
    try:
        counts = {table: con.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"] for table in ("systems", "bodies", "observations", "fits", "fit_observations", "feedback_entries")}
        observed_count = con.execute("SELECT COUNT(DISTINCT body_id) AS c FROM observations WHERE review_status <> 'rejected'").fetchone()["c"]
        tracked_count = con.execute("SELECT COUNT(*) AS c FROM bodies WHERE tracked_for_prediction = 1").fetchone()["c"]
        rows = con.execute(
            """
            WITH obs AS (
                SELECT body_id, COUNT(*) AS observations,
                       SUM(CASE WHEN review_status = 'approved' THEN 1 ELSE 0 END) AS approved,
                       SUM(CASE WHEN review_status IN ('new','needs_check') THEN 1 ELSE 0 END) AS unreviewed
                  FROM observations
                 WHERE review_status <> 'rejected'
                 GROUP BY body_id
            ), active_approved AS (
                SELECT f.*
                  FROM fits f
                  JOIN (
                        SELECT body_id, MAX(id) AS id
                          FROM fits
                         WHERE is_active = 1 AND fit_mode = 'approved' AND fit_status = 'ok'
                         GROUP BY body_id
                  ) latest ON latest.id = f.id
            ), active_provisional AS (
                SELECT f.*
                  FROM fits f
                  JOIN (
                        SELECT body_id, MAX(id) AS id
                          FROM fits
                         WHERE is_active = 1 AND fit_mode = 'provisional' AND fit_status = 'ok'
                         GROUP BY body_id
                  ) latest ON latest.id = f.id
            )
            SELECT s.name AS system_name, b.id AS body_pk, b.name AS body_name,
                   COALESCE(obs.observations, 0) AS observations,
                   COALESCE(obs.approved, 0) AS approved,
                   COALESCE(obs.unreviewed, 0) AS unreviewed,
                   b.tracked_for_prediction,
                   active_approved.id AS active_fit_id,
                   active_approved.fit_score AS active_fit_score,
                   active_provisional.id AS provisional_fit_id,
                   active_provisional.fit_score AS provisional_fit_score
              FROM bodies b JOIN systems s ON s.id = b.system_id
              LEFT JOIN obs ON obs.body_id = b.id
              LEFT JOIN active_approved ON active_approved.body_id = b.id
              LEFT JOIN active_provisional ON active_provisional.body_id = b.id
             WHERE COALESCE(obs.observations, 0) > 0 OR b.tracked_for_prediction = 1
             ORDER BY s.name, b.name
            """
        ).fetchall()
    finally:
        con.close()
    return {"counts": counts, "observed_body_count": observed_count, "tracked_body_count": tracked_count, "tracked_bodies": [row_to_dict(r) for r in rows], "bodies_with_observations": [row_to_dict(r) for r in rows if int(r["observations"] or 0) > 0]}


def enrich_system_search_model_health(con: sqlite3.Connection, system_rows: List[Dict[str, Any]]) -> None:
    """Update /systems health counters from the real confidence implementation.

    The SQL-only overview can see RMS/counts, but it cannot evaluate dynamic
    freshness, time-coverage notes, or legacy geometry exactly like a prediction.
    This helper keeps the overview and body page in sync by loading each active
    reviewed fit and calling model_confidence_dict for the current UTC time.
    """
    if not system_rows:
        return
    system_ids = [int(r["id"]) for r in system_rows if r.get("id") is not None]
    if not system_ids:
        return
    placeholders = ",".join("?" for _ in system_ids)
    body_rows = con.execute(
        f"""
        WITH obs AS (
            SELECT body_id, COUNT(*) AS observations
              FROM observations
             WHERE target_type = 'sun'
               AND review_status <> 'rejected'
             GROUP BY body_id
        ), active_approved AS (
            SELECT body_id, MAX(id) AS approved_fit_id
              FROM fits
             WHERE is_active = 1 AND fit_mode = 'approved' AND fit_status = 'ok'
             GROUP BY body_id
        ), active_provisional AS (
            SELECT body_id, MAX(id) AS provisional_fit_id
              FROM fits
             WHERE is_active = 1 AND fit_mode = 'provisional' AND fit_status = 'ok'
             GROUP BY body_id
        ), poi AS (
            SELECT body_id,
                   COUNT(*) AS poi_count,
                   SUM(CASE WHEN source = 'razz_racing_api'
                              OR lower(COALESCE(source_label, '')) LIKE '%razz racing%'
                              OR lower(COALESCE(source, '')) LIKE '%racing%'
                            THEN 1 ELSE 0 END) AS racing_poi_count
              FROM body_pois
             GROUP BY body_id
        )
        SELECT b.system_id, b.id AS body_id, b.tracked_for_prediction,
               COALESCE(obs.observations, 0) AS observations,
               active_approved.approved_fit_id,
               active_provisional.provisional_fit_id,
               COALESCE(poi.poi_count, 0) AS poi_count,
               COALESCE(poi.racing_poi_count, 0) AS racing_poi_count
          FROM bodies b
          LEFT JOIN obs ON obs.body_id = b.id
          LEFT JOIN active_approved ON active_approved.body_id = b.id
          LEFT JOIN active_provisional ON active_provisional.body_id = b.id
          LEFT JOIN poi ON poi.body_id = b.id
         WHERE b.system_id IN ({placeholders})
        """,
        system_ids,
    ).fetchall()

    by_system: Dict[int, List[sqlite3.Row]] = {}
    for row in body_rows:
        by_system.setdefault(int(row["system_id"]), []).append(row)

    target_time = model.parse_utc(dbmod.utc_now())
    for system_row in system_rows:
        sid = int(system_row.get("id"))
        high = medium = low = needs = 0
        for b in by_system.get(sid, []):
            observations = int(b["observations"] or 0)
            poi_count = int(b["poi_count"] or 0)
            racing_poi_count = int(b["racing_poi_count"] or 0)
            approved_fit_id = b["approved_fit_id"]
            provisional_fit_id = b["provisional_fit_id"]
            is_tracked = bool(
                int(b["tracked_for_prediction"] or 0)
                or observations > 0
                or approved_fit_id is not None
                or provisional_fit_id is not None
                or poi_count > 0
            )
            is_racing_only = bool(
                poi_count > 0
                and racing_poi_count == poi_count
                and observations == 0
                and approved_fit_id is None
                and provisional_fit_id is None
            )
            if not is_tracked or is_racing_only:
                continue
            if approved_fit_id is None:
                needs += 1
                low += 1
                continue
            try:
                _system, fitted, fit_id = dbmod.model_from_active_fit(con, int(b["body_id"]), fit_mode="approved")
                review_meta = fit_review_metadata(con, int(fit_id))
                conf = model.model_confidence_dict(
                    fitted,
                    target_time=target_time,
                    model_mode="approved",
                    includes_unreviewed=bool(review_meta.get("fit_uses_unverified_data")),
                )
                score = float(conf.get("score") or 0.0)
                level = str(conf.get("level") or "").strip().lower()
                note = str(conf.get("note") or "").strip()
            except Exception:
                score = 0.0
                level = "low"
                note = "Model confidence could not be calculated."
            if note or score < 65.0:
                needs += 1
            if level == "high" and not note:
                high += 1
            elif level == "medium":
                medium += 1
            else:
                low += 1
        system_row["high_confidence_body_count"] = high
        system_row["medium_confidence_body_count"] = medium
        system_row["low_confidence_body_count"] = low
        system_row["needs_observations_body_count"] = needs


@app.get("/api/systems/search")
def search_systems(
    q: str = Query("", description="Local database search"),
    limit: int = Query(20, ge=1, le=100),
    hide_racing_only: bool = False,
    has_reviewed_model: bool = False,
    needs_observations: bool = False,
    has_provisional_model: bool = False,
    has_observations: bool = False,
    confidence: str = Query("", description="Filter by confidence: high, medium, or low"),
) -> Dict[str, Any]:
    """Search local systems with lightweight model-health/filter counters.

    The public website uses this for the /systems overview.  Basic model/POI
    counters are aggregated in SQL, then active reviewed models are rechecked
    with the same confidence/observation-need logic used by predictions so the
    overview does not show a stale/short-coverage model as healthy.
    """
    confidence_filter = (confidence or "").strip().lower()
    if confidence_filter not in {"", "all", "high", "medium", "low"}:
        raise HTTPException(status_code=400, detail="confidence must be high, medium, low, all, or empty")

    con = connect()
    try:
        sql = """
            WITH obs AS (
                SELECT body_id,
                       COUNT(*) AS observations,
                       SUM(CASE WHEN review_status = 'approved' THEN 1 ELSE 0 END) AS approved_observations,
                       SUM(CASE WHEN review_status IN ('new','needs_check') THEN 1 ELSE 0 END) AS unreviewed_observations
                  FROM observations
                 WHERE target_type = 'sun'
                   AND review_status <> 'rejected'
                 GROUP BY body_id
            ), active_approved AS (
                SELECT f.*
                  FROM fits f
                  JOIN (
                        SELECT body_id, MAX(id) AS id
                          FROM fits
                         WHERE is_active = 1 AND fit_mode = 'approved' AND fit_status = 'ok'
                         GROUP BY body_id
                  ) latest ON latest.id = f.id
            ), active_provisional AS (
                SELECT f.*
                  FROM fits f
                  JOIN (
                        SELECT body_id, MAX(id) AS id
                          FROM fits
                         WHERE is_active = 1 AND fit_mode = 'provisional' AND fit_status = 'ok'
                         GROUP BY body_id
                  ) latest ON latest.id = f.id
            ), fit_err AS (
                SELECT fit_id,
                       MAX(ABS(altitude_error_deg)) AS max_altitude_error_deg
                  FROM fit_observations
                 WHERE altitude_error_deg IS NOT NULL
                 GROUP BY fit_id
            ), poi AS (
                SELECT body_id,
                       COUNT(*) AS poi_count,
                       SUM(CASE WHEN source = 'razz_racing_api'
                                  OR lower(COALESCE(source_label, '')) LIKE '%razz racing%'
                                  OR lower(COALESCE(source, '')) LIKE '%racing%'
                                THEN 1 ELSE 0 END) AS racing_poi_count
                  FROM body_pois
                 GROUP BY body_id
            ), body_base AS (
                SELECT b.system_id,
                       b.id AS body_pk,
                       b.tracked_for_prediction,
                       COALESCE(obs.observations, 0) AS observations,
                       COALESCE(obs.approved_observations, 0) AS approved_observations,
                       COALESCE(obs.unreviewed_observations, 0) AS unreviewed_observations,
                       active_approved.id AS approved_fit_id,
                       active_approved.fit_score AS approved_fit_score,
                       active_approved.rms_altitude_deg AS approved_rms_altitude_deg,
                       active_provisional.id AS provisional_fit_id,
                       active_provisional.fit_score AS provisional_fit_score,
                       COALESCE(fit_err.max_altitude_error_deg, 0.0) AS approved_max_altitude_error_deg,
                       COALESCE(poi.poi_count, 0) AS poi_count,
                       COALESCE(poi.racing_poi_count, 0) AS racing_poi_count
                  FROM bodies b
                  LEFT JOIN obs ON obs.body_id = b.id
                  LEFT JOIN active_approved ON active_approved.body_id = b.id
                  LEFT JOIN active_provisional ON active_provisional.body_id = b.id
                  LEFT JOIN fit_err ON fit_err.fit_id = active_approved.id
                  LEFT JOIN poi ON poi.body_id = b.id
            ), body_flags_1 AS (
                SELECT *,
                       CASE WHEN tracked_for_prediction = 1
                                  OR observations > 0
                                  OR approved_fit_id IS NOT NULL
                                  OR provisional_fit_id IS NOT NULL
                                  OR poi_count > 0
                            THEN 1 ELSE 0 END AS is_tracked,
                       CASE WHEN poi_count > 0
                                  AND racing_poi_count = poi_count
                                  AND observations = 0
                                  AND approved_fit_id IS NULL
                                  AND provisional_fit_id IS NULL
                            THEN 1 ELSE 0 END AS is_racing_only
                  FROM body_base
            ), body_flags AS (
                SELECT *,
                       CASE WHEN approved_fit_id IS NOT NULL THEN 1 ELSE 0 END AS has_approved_fit,
                       CASE WHEN provisional_fit_id IS NOT NULL THEN 1 ELSE 0 END AS has_provisional_fit,
                       CASE WHEN observations > 0 THEN 1 ELSE 0 END AS has_observations,
                       CASE WHEN approved_fit_id IS NOT NULL
                                  AND approved_observations >= 4
                                  AND approved_rms_altitude_deg IS NOT NULL
                                  AND approved_rms_altitude_deg <= 1.5
                                  AND approved_max_altitude_error_deg <= 3.0
                            THEN 1 ELSE 0 END AS high_confidence,
                       CASE WHEN is_tracked = 1
                                  AND is_racing_only = 0
                                  AND (
                                      approved_fit_id IS NULL
                                      OR approved_observations < 4
                                      OR approved_rms_altitude_deg IS NULL
                                      OR approved_rms_altitude_deg > 3.0
                                      OR approved_max_altitude_error_deg > 6.0
                                  )
                            THEN 1 ELSE 0 END AS low_confidence,
                       CASE WHEN is_tracked = 1
                                  AND is_racing_only = 0
                                  AND (
                                      approved_fit_id IS NULL
                                      OR approved_observations < 4
                                      OR approved_rms_altitude_deg IS NULL
                                      OR approved_rms_altitude_deg > 3.0
                                      OR approved_max_altitude_error_deg > 6.0
                                  )
                            THEN 1 ELSE 0 END AS needs_observations
                  FROM body_flags_1
            ), system_flags AS (
                SELECT s.*,
                       COALESCE(SUM(body_flags.is_tracked), 0) AS tracked_body_count,
                       COALESCE(SUM(body_flags.has_observations), 0) AS observed_body_count,
                       COALESCE(SUM(body_flags.observations), 0) AS observation_count,
                       COALESCE(SUM(body_flags.approved_observations), 0) AS approved_observation_count,
                       COALESCE(SUM(body_flags.unreviewed_observations), 0) AS unreviewed_observation_count,
                       COALESCE(SUM(body_flags.has_approved_fit), 0) AS approved_model_count,
                       COALESCE(SUM(body_flags.has_provisional_fit), 0) AS provisional_model_count,
                       COALESCE(SUM(body_flags.needs_observations), 0) AS needs_observations_body_count,
                       COALESCE(SUM(body_flags.high_confidence), 0) AS high_confidence_body_count,
                       COALESCE(SUM(body_flags.low_confidence), 0) AS low_confidence_body_count,
                       0 AS medium_confidence_body_count,
                       COALESCE(SUM(body_flags.poi_count), 0) AS poi_count,
                       COALESCE(SUM(body_flags.racing_poi_count), 0) AS racing_poi_count,
                       COALESCE(SUM(body_flags.is_racing_only), 0) AS racing_only_body_count,
                       CASE WHEN COALESCE(SUM(body_flags.is_tracked), 0) > 0
                                  AND COALESCE(SUM(body_flags.is_tracked), 0) = COALESCE(SUM(body_flags.is_racing_only), 0)
                            THEN 1 ELSE 0 END AS system_is_racing_only,
                       CASE WHEN COALESCE(SUM(body_flags.is_tracked), 0) = 1
                            THEN MIN(CASE WHEN body_flags.is_tracked = 1 THEN body_flags.body_pk END)
                            ELSE NULL END AS single_tracked_body_id
                  FROM systems s
                  LEFT JOIN body_flags ON body_flags.system_id = s.id
                 GROUP BY s.id
            )
            SELECT * FROM system_flags
             WHERE 1 = 1
        """
        params: List[Any] = []
        if q.strip():
            sql += " AND (lower(name) LIKE lower(?) OR CAST(system_address AS TEXT) = ?)"
            params.extend([f"%{q.strip()}%", q.strip()])
        if hide_racing_only:
            sql += " AND system_is_racing_only = 0"
        if has_reviewed_model:
            sql += " AND approved_model_count > 0"
        if has_provisional_model:
            sql += " AND provisional_model_count > 0"
        if has_observations:
            sql += " AND observed_body_count > 0"
        # needs_observations and confidence are applied after the rows are
        # enriched with the current model_confidence_dict output.  This keeps the
        # systems page consistent with body/prediction pages, especially for
        # dynamic freshness and short observation-coverage notes.
        post_filtering = bool(needs_observations or confidence_filter in {"high", "medium", "low"})
        sql += " ORDER BY name LIMIT ?"
        params.append(1000 if post_filtering else limit)
        rows = [row_to_dict(r) for r in con.execute(sql, params).fetchall()]
        enrich_system_search_model_health(con, rows)
        if needs_observations:
            rows = [r for r in rows if int(r.get("needs_observations_body_count") or 0) > 0]
        if confidence_filter == "high":
            rows = [r for r in rows if int(r.get("high_confidence_body_count") or 0) > 0]
        elif confidence_filter == "medium":
            rows = [r for r in rows if int(r.get("medium_confidence_body_count") or 0) > 0]
        elif confidence_filter == "low":
            rows = [r for r in rows if int(r.get("low_confidence_body_count") or 0) > 0]
        rows = rows[:limit]
    finally:
        con.close()
    return {"results": rows}


@app.get("/api/spansh/search")
def spansh_search(system_name: str, limit: int = Query(20, ge=1, le=100)) -> Dict[str, Any]:
    try:
        results = dbmod.spansh_search_systems(system_name, limit)
        return {"results": results}
    except Exception as exc:
        raise http_error_from_exception(exc)


@app.get("/api/spansh/resolve")
def spansh_resolve(system_name: str) -> Dict[str, Any]:
    try:
        address, resolved_name, candidates = dbmod.resolve_spansh_system_address(system_name)
        return {"system_name": resolved_name, "system_address": address, "spansh_candidates": candidates}
    except Exception as exc:
        raise http_error_from_exception(exc)


@app.post("/api/systems/import")
def import_spansh(req: SpanshImportRequest) -> Dict[str, Any]:
    try:
        with WRITE_LOCK:
            system_id, body_pk, matched_body_name = dbmod.import_spansh_system(
                DB_PATH,
                req.system_name,
                req.body_name,
                req.system_address,
                fetch_body_details=req.fetch_body_details,
            )
            con_track = connect_write()
            try:
                con_track.execute("UPDATE bodies SET tracked_for_prediction = 1, updated_at_utc = ? WHERE id = ?", (dbmod.utc_now(), body_pk))
                con_track.commit()
            finally:
                con_track.close()
            fit_id = None
            if req.fit:
                fit_id = dbmod.fit_body(DB_PATH, req.system_name, matched_body_name, req.use_heading, req.time_weighting, req.time_half_life_hours, req.include_unreviewed)
    except Exception as exc:
        raise http_error_from_exception(exc)

    con = connect()
    try:
        system = row_to_dict(get_system_row_or_404(con, system_id))
        body = body_public_dict(get_body_row_or_404(con, body_pk))
    finally:
        con.close()
    return {"system": system, "selected_body": body, "matched_body_name": matched_body_name, "fit_id": fit_id}


@app.get("/api/systems/{system_id}")
def get_system(system_id: int) -> Dict[str, Any]:
    con = connect()
    try:
        system = row_to_dict(get_system_row_or_404(con, system_id))
        body_count = con.execute("SELECT COUNT(*) AS c FROM bodies WHERE system_id = ?", (system_id,)).fetchone()["c"]
    finally:
        con.close()
    system["body_count"] = body_count
    return system


@app.get("/api/systems/{system_id}/stars")
def get_system_stars(system_id: int) -> Dict[str, Any]:
    con = connect()
    try:
        get_system_row_or_404(con, system_id)
        rows = con.execute(
            """
            SELECT id, body_id, body_id64, name, subtype, star_type, is_landable
              FROM bodies
             WHERE system_id = ? AND lower(COALESCE(body_type, '')) = 'star'
             ORDER BY COALESCE(body_id, 999999), name
            """,
            (system_id,),
        ).fetchall()
    finally:
        con.close()
    return {"results": [row_to_dict(r) for r in rows]}


@app.get("/api/systems/by-address/{system_address}")
def get_system_by_address(system_address: int) -> Dict[str, Any]:
    con = connect()
    try:
        row = con.execute("SELECT * FROM systems WHERE system_address = ?", (system_address,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"System address not found: {system_address}")
        system = row_to_dict(row)
    finally:
        con.close()
    return system


@app.get("/api/systems/{system_id}/bodies")
def get_bodies(system_id: int, only_landable: bool = False) -> Dict[str, Any]:
    con = connect()
    try:
        get_system_row_or_404(con, system_id)
        sql = """
            WITH obs AS (
                SELECT body_id, COUNT(*) AS observations,
                       SUM(CASE WHEN review_status = 'approved' THEN 1 ELSE 0 END) AS approved,
                       SUM(CASE WHEN review_status IN ('new','needs_check') THEN 1 ELSE 0 END) AS unreviewed
                  FROM observations
                 WHERE review_status <> 'rejected'
                 GROUP BY body_id
            ), active_approved AS (
                SELECT f.*
                  FROM fits f
                  JOIN (
                        SELECT body_id, MAX(id) AS id
                          FROM fits
                         WHERE is_active = 1 AND fit_mode = 'approved' AND fit_status = 'ok'
                         GROUP BY body_id
                  ) latest ON latest.id = f.id
            ), active_provisional AS (
                SELECT f.*
                  FROM fits f
                  JOIN (
                        SELECT body_id, MAX(id) AS id
                          FROM fits
                         WHERE is_active = 1 AND fit_mode = 'provisional' AND fit_status = 'ok'
                         GROUP BY body_id
                  ) latest ON latest.id = f.id
            )
            SELECT b.*, s.name AS system_name, s.system_address,
                   COALESCE(obs.observations, 0) AS observations,
                   COALESCE(obs.approved, 0) AS approved,
                   COALESCE(obs.unreviewed, 0) AS unreviewed,
                   active_approved.id AS active_fit_id,
                   active_approved.fit_score AS active_fit_score,
                   active_provisional.id AS provisional_fit_id,
                   active_provisional.fit_score AS provisional_fit_score
              FROM bodies b JOIN systems s ON s.id = b.system_id
              LEFT JOIN obs ON obs.body_id = b.id
              LEFT JOIN active_approved ON active_approved.body_id = b.id
              LEFT JOIN active_provisional ON active_provisional.body_id = b.id
             WHERE b.system_id = ?
        """
        params: List[Any] = [system_id]
        if only_landable:
            sql += " AND b.is_landable = 1"
        sql += " ORDER BY COALESCE(b.body_id, 999999), b.name"
        rows = con.execute(sql, params).fetchall()
    finally:
        con.close()
    return {"results": [body_public_dict(r) for r in rows]}


@app.get("/api/bodies/{body_id}")
def get_body(body_id: int) -> Dict[str, Any]:
    con = connect()
    try:
        body = body_public_dict(get_body_row_or_404(con, body_id))
        obs_counts = con.execute(
            "SELECT review_status, COUNT(*) AS c FROM observations WHERE body_id = ? GROUP BY review_status",
            (body_id,),
        ).fetchall()
        approved_fit = con.execute("SELECT * FROM fits WHERE body_id = ? AND fit_mode = 'approved' AND is_active = 1 ORDER BY id DESC LIMIT 1", (body_id,)).fetchone()
        provisional_fit = con.execute("SELECT * FROM fits WHERE body_id = ? AND fit_mode = 'provisional' AND is_active = 1 ORDER BY id DESC LIMIT 1", (body_id,)).fetchone()
    finally:
        con.close()
    body["observation_counts"] = {r["review_status"]: r["c"] for r in obs_counts}
    body["active_fit"] = None if approved_fit is None else row_to_dict(approved_fit)
    body["approved_fit"] = None if approved_fit is None else row_to_dict(approved_fit)
    body["provisional_fit"] = None if provisional_fit is None else row_to_dict(provisional_fit)
    return body


@app.get("/api/bodies/{body_id}/observation-spacing")
def get_observation_spacing(body_id: int, time: Optional[str] = None) -> Dict[str, Any]:
    con = connect()
    try:
        get_body_row_or_404(con, body_id)
        return observation_spacing_recommendation(con, body_id, target_time_utc=time)
    finally:
        con.close()


@app.get("/api/bodies/{body_id}/provisional/status")
def get_provisional_status(body_id: int, auto_enqueue: bool = False) -> Dict[str, Any]:
    con = connect()
    try:
        get_body_row_or_404(con, body_id)
        pending = pending_unreviewed_count(con, body_id)
        settings = current_provisional_settings(con, body_id)
        ready, fit, fp = provisional_fit_ready(con, body_id, settings)
        latest_job = con.execute(
            """
            SELECT * FROM background_fit_jobs
             WHERE body_id = ? AND fit_mode = 'provisional'
             ORDER BY id DESC LIMIT 1
            """,
            (body_id,),
        ).fetchone()
    finally:
        con.close()

    queued_info: Optional[Dict[str, Any]] = None
    if auto_enqueue and pending > 0 and not ready:
        queued_info = enqueue_provisional_fit(body_id, "auto_prepare_on_status_check")
        # Refresh latest job after queuing.
        con = connect()
        try:
            latest_job = con.execute(
                """
                SELECT * FROM background_fit_jobs
                 WHERE body_id = ? AND fit_mode = 'provisional'
                 ORDER BY id DESC LIMIT 1
                """,
                (body_id,),
            ).fetchone()
        finally:
            con.close()

    # Keep the response field compatible, but derive it from the shared queue.
    memory_state = {} if latest_job is None else {
        "state": "idle" if latest_job["status"] in {"done", "superseded"} else latest_job["status"],
        "job_id": int(latest_job["id"]), "last_error": latest_job["error"],
        "fit_mode": "provisional", "rerun_requested": False,
    }

    return {
        "body_id": body_id,
        "pending_unreviewed_count": pending,
        "ready": ready,
        "fit_id": None if fit is None else int(fit["id"]),
        "fit_score": None if fit is None else fit["fit_score"],
        "observation_fingerprint": fp,
        "active_fit_fingerprint": None if fit is None else fit["observation_fingerprint"],
        "settings": settings,
        "latest_job": None if latest_job is None else row_to_dict(latest_job),
        "memory_state": memory_state,
        "enqueue_result": queued_info,
    }


@app.post("/api/bodies/{body_id}/provisional/ensure")
def ensure_provisional_fit(body_id: int, reason: str = "manual_request") -> Dict[str, Any]:
    get_body_id = body_id  # keeps FastAPI docs readable while avoiding accidental shadowing later
    return enqueue_provisional_fit(get_body_id, reason)


@app.get("/api/bodies/{body_id}/fit")
def get_fit(body_id: int, include_residuals: bool = True, model_mode: str = "approved") -> Dict[str, Any]:
    con = connect()
    try:
        get_body_row_or_404(con, body_id)
        mode = (model_mode or "approved").strip().lower()
        if mode not in {"approved", "provisional"}:
            raise HTTPException(status_code=400, detail="model_mode must be approved or provisional")
        fit = con.execute("SELECT * FROM fits WHERE body_id = ? AND fit_mode = ? AND is_active = 1 AND fit_status = 'ok' ORDER BY id DESC LIMIT 1", (body_id, mode)).fetchone()
        if not fit:
            raise HTTPException(status_code=404, detail=f"No active {mode} fit for this body")
        data = row_to_dict(fit)
        # Parse params_json safely without mutating compatibility fields.
        import json as _json
        data["params"] = _json.loads(fit["params_json"]) if fit["params_json"] else None
        review_meta = fit_review_metadata(con, int(fit["id"]))
        data.update(review_meta)
        try:
            _system, _fitted, _fit_id = dbmod.model_from_active_fit(con, body_id, fit_mode=mode)
            # Rebuild the public params summary from the loaded model so legacy
            # fits created before sun_geometry_mode existed still display the
            # geometry mode they are now correctly loaded with.
            data["params"] = model.model_summary_dict(_fitted)
            data["model_confidence"] = model.model_confidence_dict(
                _fitted,
                target_time=model.parse_utc(dbmod.utc_now()),
                model_mode=mode,
                includes_unreviewed=bool(review_meta.get("fit_uses_unverified_data")),
            )
        except Exception:
            data["model_confidence"] = None
        if include_residuals:
            rows = con.execute(
                """
                SELECT fo.*, o.timestamp_utc, o.lat, o.lon, o.observation, o.elevation, o.heading, o.quality, o.note, o.review_status
                  FROM fit_observations fo JOIN observations o ON o.id = fo.observation_id
                 WHERE fo.fit_id = ? ORDER BY o.timestamp_utc
                """,
                (fit["id"],),
            ).fetchall()
            data["residuals"] = [row_to_dict(r) for r in rows]
    finally:
        con.close()
    return data


def build_prediction_response(
    con: sqlite3.Connection,
    body_id: int,
    time: str,
    prediction_hours: float,
    model_mode: str,
    fallback_transitions: int,
    max_extended_hours: float,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    poi_id: Optional[int] = None,
    include_sun_peak: bool = True,
    persist_prediction_cache: bool = True,
) -> Dict[str, Any]:
    get_body_row_or_404(con, body_id)
    mode = (model_mode or "approved").strip().lower()
    if mode not in {"approved", "provisional"}:
        raise HTTPException(status_code=400, detail="model_mode must be approved or provisional")

    poi_row: Optional[sqlite3.Row] = None
    if poi_id is not None:
        poi_row = get_poi_row_or_404(con, int(poi_id))
        if int(poi_row["body_id"]) != int(body_id):
            raise HTTPException(status_code=400, detail="poi_id does not belong to this body")
        poi_lat = float(poi_row["lat"])
        poi_lon = float(poi_row["lon"])
        if lat is not None and abs(float(lat) - poi_lat) > 0.00001:
            raise HTTPException(status_code=400, detail="lat does not match poi_id; omit lat/lon or use a manual prediction without poi_id")
        if lon is not None and abs(float(lon) - poi_lon) > 0.00001:
            raise HTTPException(status_code=400, detail="lon does not match poi_id; omit lat/lon or use a manual prediction without poi_id")
        lat = poi_lat
        lon = poi_lon

    if lat is None or lon is None:
        raise HTTPException(status_code=400, detail="lat and lon are required unless poi_id is provided")

    system, fitted, fit_id = dbmod.model_from_active_fit(con, body_id, fit_mode=mode)
    target_dt = model.parse_utc(time)
    cached_crossings = None
    cached_crossing_search_hours = None
    cached_search_meta = None
    cache_info: Dict[str, Any] = {"status": "not_applicable", "enabled": POI_TRANSITION_CACHE_ENABLED}
    if poi_row is not None:
        cached_crossings, cached_crossing_search_hours, cached_search_meta, cache_info = get_or_refresh_poi_transition_cache(
            con,
            poi_row,
            fitted,
            int(fit_id),
            mode,
            target_dt,
            prediction_hours,
            fallback_transitions,
            max_extended_hours,
        )

    prediction = model.calculate_prediction(
        fitted,
        system,
        target_dt,
        float(lat),
        float(lon),
        prediction_hours=prediction_hours,
        min_fallback_transitions=fallback_transitions,
        max_extended_prediction_hours=max_extended_hours,
        cached_crossings=cached_crossings,
        cached_crossing_search_hours=cached_crossing_search_hours,
        cached_search_meta=cached_search_meta,
        include_sun_peak=include_sun_peak,
    )
    prediction["model_mode"] = mode
    review_meta = fit_review_metadata(con, int(fit_id))
    prediction.update(review_meta)
    prediction["model_confidence"] = model.model_confidence_dict(
        fitted,
        target_time=target_dt,
        model_mode=mode,
        includes_unreviewed=bool(review_meta.get("fit_uses_unverified_data")),
    )
    prediction["poi_transition_cache"] = cache_info
    if poi_row is not None:
        prediction["poi_id"] = int(poi_row["id"])
        prediction["poi_name"] = str(poi_row["name"])
    if PREDICTION_CACHE_ENABLED and persist_prediction_cache:
        with WRITE_LOCK:
            begin_write_transaction(con)
            con.execute(
                "INSERT INTO prediction_cache(body_id, fit_id, lat, lon, target_time_utc, prediction_json, created_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (body_id, fit_id, float(lat), float(lon), prediction["target_time_utc"], dbmod.json_dumps(prediction), dbmod.utc_now()),
            )
            con.commit()
    prediction["prediction_cache_enabled"] = bool(PREDICTION_CACHE_ENABLED)
    prediction["prediction_cache_persisted"] = bool(PREDICTION_CACHE_ENABLED and persist_prediction_cache)
    prediction["fit_id"] = fit_id
    return prediction


@app.get("/api/bodies/{body_id}/prediction")
def predict(
    body_id: int,
    time: str = Query(...),
    lat: Optional[float] = Query(None),
    lon: Optional[float] = Query(None),
    poi_id: Optional[int] = Query(None),
    prediction_hours: float = Query(72.0, ge=1.0, le=168.0),
    model_mode: str = "approved",
    fallback_transitions: int = Query(model.DEFAULT_MIN_FALLBACK_TRANSITIONS, ge=1, le=12),
    max_extended_hours: float = Query(model.DEFAULT_MAX_EXTENDED_PREDICTION_HOURS, ge=1.0, le=8760.0),
    include_sun_peak: bool = Query(True),
    persist_prediction_cache: bool = Query(True),
) -> Dict[str, Any]:
    con = connect()
    try:
        return build_prediction_response(
            con,
            body_id,
            time,
            prediction_hours,
            model_mode,
            fallback_transitions,
            max_extended_hours,
            lat=lat,
            lon=lon,
            poi_id=poi_id,
            include_sun_peak=include_sun_peak,
            persist_prediction_cache=persist_prediction_cache,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise http_error_from_exception(exc)
    finally:
        con.close()


@app.get("/api/pois/{poi_id}/prediction")
def predict_poi(
    poi_id: int,
    time: str = Query(...),
    prediction_hours: float = Query(72.0, ge=1.0, le=168.0),
    model_mode: str = "approved",
    fallback_transitions: int = Query(model.DEFAULT_MIN_FALLBACK_TRANSITIONS, ge=1, le=12),
    max_extended_hours: float = Query(model.DEFAULT_MAX_EXTENDED_PREDICTION_HOURS, ge=1.0, le=8760.0),
    include_sun_peak: bool = Query(True),
) -> Dict[str, Any]:
    con = connect()
    try:
        poi_row = get_poi_row_or_404(con, int(poi_id))
        return build_prediction_response(
            con,
            int(poi_row["body_id"]),
            time,
            prediction_hours,
            model_mode,
            fallback_transitions,
            max_extended_hours,
            poi_id=int(poi_id),
            include_sun_peak=include_sun_peak,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise http_error_from_exception(exc)
    finally:
        con.close()


@app.post("/api/bodies/{body_id}/observations")
def add_observation(body_id: int, req: ObservationCreate) -> Dict[str, Any]:
    if req.observation in {"elevation", "altitude", "sun_altitude", "alt"} and req.elevation is None:
        raise HTTPException(status_code=400, detail="Elevation observations need an elevation value")
    try:
        ts = model.format_utc(model.parse_utc(req.timestamp_utc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Bad timestamp_utc: {exc}")

    with WRITE_LOCK:
        con = connect_write()
        try:
            body = get_body_row_or_404(con, body_id)
            system_id = int(body["system_id"])
            norm = {"timestamp_utc": ts, "lat": req.lat, "lon": req.lon, "observation": req.observation, "elevation": req.elevation, "heading": req.heading}
            ohash = dbmod.observation_hash(system_id, body_id, norm)
            now = dbmod.utc_now()
            con.execute(
                """
                INSERT INTO observations(
                    obs_hash, system_id, body_id, observer_name, timestamp_utc, lat, lon,
                    observation, elevation, heading, quality, note, source,
                    target_type, review_status, created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sun', ?, ?, ?)
                ON CONFLICT(obs_hash) DO UPDATE SET
                    observer_name = excluded.observer_name,
                    quality = excluded.quality,
                    note = excluded.note,
                    source = excluded.source,
                    review_status = excluded.review_status,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (ohash, system_id, body_id, req.observer_name, ts, req.lat, req.lon, req.observation,
                 req.elevation, req.heading, req.quality, req.note, req.source, req.review_status, now, now),
            )
            row = con.execute(
                """
                SELECT o.*, s.name AS system_name, b.name AS body_name
                  FROM observations o JOIN systems s ON s.id = o.system_id JOIN bodies b ON b.id = o.body_id
                 WHERE o.obs_hash = ?
                """,
                (ohash,),
            ).fetchone()
            spacing_decision = calculate_and_store_observation_spacing(con, int(row["id"]))
            row = con.execute(
                """
                SELECT o.*, s.name AS system_name, b.name AS body_name
                  FROM observations o JOIN systems s ON s.id = o.system_id JOIN bodies b ON b.id = o.body_id
                 WHERE o.id = ?
                """,
                (int(row["id"]),),
            ).fetchone()
            public_row = observation_public_dict(row)
            public_row["observation_spacing"] = spacing_decision
            insert_audit(con, "observation", int(row["id"]), "api_upsert_observation", None, public_row, req.observer_name or "api")
            try:
                decision = evaluate_observation_automation(con, int(row["id"]), persist=True, actor="automation")
                public_row.update(decision)
            except Exception as exc:
                public_row["automation_error"] = str(exc)
            con.commit()
        except sqlite3.OperationalError as exc:
            raise http_error_from_exception(exc)
        finally:
            con.close()

    # Do not make the submitter wait for a slow Raspberry Pi fit. Queue the
    # provisional model in the background; reviewed model remains the default.
    try:
        public_row["provisional_job"] = enqueue_provisional_fit(body_id, "observation_submitted")
    except Exception as exc:
        public_row["provisional_job"] = {"queued": False, "error": str(exc)}
    return public_row


@app.get("/api/bodies/{body_id}/pois")
def list_body_pois(body_id: int, public_only: bool = True) -> Dict[str, Any]:
    con = connect()
    try:
        get_body_row_or_404(con, body_id)
        clauses = ["p.body_id = ?"]
        params: List[Any] = [body_id]
        if public_only:
            clauses.append("p.is_public = 1")
            clauses.append("p.review_status = 'approved'")
        rows = con.execute(
            f"""
            SELECT p.*, b.name AS body_name, b.system_id, s.name AS system_name
              FROM body_pois p
              JOIN bodies b ON b.id = p.body_id
              JOIN systems s ON s.id = b.system_id
             WHERE {' AND '.join(clauses)}
             ORDER BY lower(p.name), p.id
            """,
            params,
        ).fetchall()
    finally:
        con.close()
    return {"results": [poi_public_dict(r) for r in rows]}


@app.get("/api/pois/{poi_id}")
def get_poi(poi_id: int, public_only: bool = True) -> Dict[str, Any]:
    con = connect()
    try:
        row = get_poi_row_or_404(con, poi_id)
        if public_only and (not bool(row["is_public"]) or str(row["review_status"]) != "approved"):
            raise HTTPException(status_code=404, detail="POI not found")
        return poi_public_dict(row)
    finally:
        con.close()


def fetch_razz_racing_list(limit: int = 200) -> List[Dict[str, Any]]:
    data = dbmod.http_get_json(RAZZ_RACING_LIST_URL, timeout=45.0, retries=1)
    if not isinstance(data, list):
        raise HTTPException(status_code=502, detail="Razz Racing list did not return a list")
    races: List[Dict[str, Any]] = []
    for idx, entry in enumerate(data[:limit]):
        if not isinstance(entry, list) or len(entry) < 3:
            continue
        platform = str(entry[7]).strip().upper() if len(entry) > 7 and entry[7] is not None else ""
        races.append({
            "key": str(entry[0]),
            "name": str(entry[1]) if len(entry) > 1 else str(entry[0]),
            "system_name": str(entry[2]) if len(entry) > 2 else "",
            "coords_xyz": str(entry[4]) if len(entry) > 4 else "",
            "platform": platform,
            "is_horizons": platform == "HORIZONS",
            "raw_index": idx,
        })
    return races


def fetch_razz_race_detail(race_key: str) -> Dict[str, Any]:
    url = RAZZ_RACING_DATA_URL_PREFIX + urllib.parse.quote(str(race_key), safe="")
    data = dbmod.http_get_json(url, timeout=45.0, retries=1)
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise HTTPException(status_code=502, detail=f"Razz Racing detail has unexpected format for {race_key}")
    first = data[0]
    return {
        "source_url": url,
        "description": str(first[0]) if len(first) > 0 and first[0] is not None else "",
        "waypoints": str(first[1]) if len(first) > 1 and first[1] is not None else "",
    }


def parse_razz_start_waypoint(waypoints: str, fallback_system: str = "") -> Dict[str, Any]:
    first = (waypoints or "").split("``", 1)[0].strip()
    if not first:
        return {"surface_start": False, "reason": "empty waypoints"}
    start_type = ""
    payload = first
    if ":" in first:
        start_type, payload = first.split(":", 1)
    match = re.search(r"(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)", payload)
    if not match:
        return {"surface_start": False, "reason": "no lat/lon in first waypoint", "start_type": start_type, "raw_start": first}
    lat = float(match.group(1))
    lon = float(match.group(2))
    before = payload[:match.start()]
    after = payload[match.end():]
    tokens = [t.strip() for t in re.split(r"~+", before) if t.strip()]
    system_name = tokens[0] if tokens else fallback_system
    body_name = tokens[-1] if len(tokens) >= 2 else ""
    note_tokens = [t.strip() for t in re.split(r"~+", after) if t.strip()]
    note = ""
    for token in note_tokens:
        # Skip numeric/radius-like fields and terse aliases. Keep the first readable instruction.
        if re.fullmatch(r"-?\d+(?:\.\d+)?", token):
            continue
        if token.startswith("^"):
            continue
        note = token.replace("^^Terse:", " Terse: ").strip()
        break
    return {
        "surface_start": True,
        "start_type": start_type,
        "system_name": system_name,
        "body_name": body_name,
        "lat": lat,
        "lon": lon,
        "start_note": note,
        "raw_start": first,
    }


def build_razz_preview(limit: int = 200) -> List[Dict[str, Any]]:
    previews: List[Dict[str, Any]] = []
    for race in fetch_razz_racing_list(limit):
        item = dict(race)
        if race.get("is_horizons"):
            item.update({
                "surface_start": False,
                "reason": "Horizons race skipped",
                "description": "",
                "source_url": "",
            })
            previews.append(item)
            continue
        try:
            detail = fetch_razz_race_detail(race["key"])
            parsed = parse_razz_start_waypoint(detail.get("waypoints", ""), race.get("system_name", ""))
            item.update({
                "description": detail.get("description", ""),
                "source_url": detail.get("source_url", ""),
                **parsed,
            })
        except Exception as exc:
            item.update({"surface_start": False, "reason": str(exc)})
        previews.append(item)
    return previews


def find_body_by_names(con: sqlite3.Connection, system_name: str, body_name: str) -> Optional[int]:
    row = con.execute(
        """
        SELECT b.id
          FROM bodies b JOIN systems s ON s.id = b.system_id
         WHERE lower(s.name) = lower(?) AND lower(b.name) = lower(?)
         LIMIT 1
        """,
        (system_name, body_name),
    ).fetchone()
    return int(row["id"]) if row else None


def upsert_razz_poi_for_body(con: sqlite3.Connection, body_id: int, race: Dict[str, Any], review_status: str, make_public: bool, actor: str) -> int:
    now = dbmod.utc_now()
    name = str(race.get("name") or race.get("key"))
    # Keep the public POI description clean: only the race description itself.
    # Start instructions and source labels are stored separately in metadata.
    description = str(race.get("description") or "").strip()
    existing = con.execute(
        "SELECT id FROM body_pois WHERE source = 'razz_racing_api' AND source_id = ? LIMIT 1",
        (str(race.get("key", "")),),
    ).fetchone()
    reviewed_at = now if review_status == "approved" else None
    reviewed_by = actor if review_status == "approved" else None
    if existing:
        poi_id = int(existing["id"])
        old = get_poi_row_or_404(con, poi_id)
        con.execute(
            """
            UPDATE body_pois
               SET body_id = ?, name = ?, lat = ?, lon = ?, description = ?, is_public = ?, review_status = ?, submitter_name = ?, reviewed_at_utc = ?, reviewed_by = ?, source_url = ?, source_label = ?, updated_at_utc = ?, updated_by = ?
             WHERE id = ?
            """,
            (body_id, name, race["lat"], race["lon"], description, 1 if make_public else 0, review_status, "Razz Racing API", reviewed_at, reviewed_by, race.get("source_url", ""), "Razz Racing API", now, actor, poi_id),
        )
        row = get_poi_row_or_404(con, poi_id)
        insert_audit(con, "poi", poi_id, "api_import_razz_poi_update", poi_public_dict(old), poi_public_dict(row), actor)
        return poi_id
    cur = con.execute(
        """
        INSERT INTO body_pois(body_id, name, lat, lon, description, is_public, review_status, submitter_name, reviewed_at_utc, reviewed_by, source, source_id, source_url, source_label, created_at_utc, updated_at_utc, created_by, updated_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'razz_racing_api', ?, ?, 'Razz Racing API', ?, ?, ?, ?)
        """,
        (body_id, name, race["lat"], race["lon"], description, 1 if make_public else 0, review_status, "Razz Racing API", reviewed_at, reviewed_by, str(race.get("key", "")), race.get("source_url", ""), now, now, actor, actor),
    )
    poi_id = int(cur.lastrowid)
    row = get_poi_row_or_404(con, poi_id)
    insert_audit(con, "poi", poi_id, "api_import_razz_poi_create", None, poi_public_dict(row), actor)
    return poi_id


@app.get("/api/admin/racing/preview")
def admin_racing_preview(limit: int = Query(25, ge=1, le=200)) -> Dict[str, Any]:
    items = build_razz_preview(limit)
    return {"source": "razz_racing_api", "count": len(items), "results": items}


def import_razz_racing_pois(
    *,
    limit: int,
    import_missing_systems: bool,
    review_status: str,
    make_public: bool,
    actor: str,
) -> Dict[str, Any]:
    previews = build_razz_preview(limit)
    imported: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for race in previews:
        if not race.get("surface_start"):
            skipped.append({"key": race.get("key"), "name": race.get("name"), "reason": race.get("reason", "not a surface start")})
            continue
        system_name = str(race.get("system_name") or "").strip()
        body_name = str(race.get("body_name") or "").strip()
        if not system_name or not body_name:
            skipped.append({"key": race.get("key"), "name": race.get("name"), "reason": "missing system/body in race data"})
            continue
        con = connect()
        try:
            body_id = find_body_by_names(con, system_name, body_name)
        finally:
            con.close()
        if body_id is None and import_missing_systems:
            try:
                _, body_id, matched = dbmod.import_spansh_system(DB_PATH, system_name, body_name, None, fetch_body_details=True)
                body_name = matched
                with WRITE_LOCK:
                    con_track = connect_write()
                    try:
                        con_track.execute("UPDATE bodies SET tracked_for_prediction = 1, updated_at_utc = ? WHERE id = ?", (dbmod.utc_now(), body_id))
                        con_track.commit()
                    finally:
                        con_track.close()
            except Exception as exc:
                skipped.append({"key": race.get("key"), "name": race.get("name"), "system_name": system_name, "body_name": body_name, "reason": f"Spansh import/body match failed: {exc}"})
                continue
        if body_id is None:
            skipped.append({"key": race.get("key"), "name": race.get("name"), "system_name": system_name, "body_name": body_name, "reason": "body not in database; enable import missing systems"})
            continue
        with WRITE_LOCK:
            con = connect_write()
            try:
                con.execute("UPDATE bodies SET tracked_for_prediction = 1, updated_at_utc = ? WHERE id = ?", (dbmod.utc_now(), body_id))
                poi_id = upsert_razz_poi_for_body(con, body_id, race, review_status, make_public, actor)
                insert_audit(con, "poi", poi_id, "api_import_razz_racing", None, {"race_key": race.get("key"), "race_name": race.get("name"), "body_id": body_id}, actor)
                con.commit()
            finally:
                con.close()
        imported.append({"key": race.get("key"), "name": race.get("name"), "system_name": system_name, "body_name": body_name, "poi_id": poi_id})
    horizons_skipped = sum(1 for row in skipped if str(row.get("reason") or "").lower().startswith("horizons"))
    return {
        "source": "razz_racing_api",
        "limit": int(limit),
        "review_status": review_status,
        "make_public": bool(make_public),
        "import_missing_systems": bool(import_missing_systems),
        "imported_count": len(imported),
        "skipped_count": len(skipped),
        "horizons_skipped": int(horizons_skipped),
        "imported": imported,
        "skipped": skipped,
    }


@app.post("/api/admin/racing/import")
def admin_racing_import(req: RacingImportRequest) -> Dict[str, Any]:
    return import_razz_racing_pois(
        limit=req.limit,
        import_missing_systems=req.import_missing_systems,
        review_status=req.review_status,
        make_public=req.make_public,
        actor=req.actor,
    )


@app.post("/api/feedback")
def submit_feedback(req: FeedbackCreate) -> Dict[str, Any]:
    with WRITE_LOCK:
        con = connect_write()
        try:
            now = dbmod.utc_now()
            cur = con.execute(
                """
                INSERT INTO feedback_entries(submitter_name, feedback_type, title, message, context, status, internal_note, created_at_utc, updated_at_utc)
                VALUES (?, ?, ?, ?, ?, 'new', '', ?, ?)
                """,
                (req.submitter_name, req.feedback_type, req.title, req.message, req.context, now, now),
            )
            feedback_id = int(cur.lastrowid)
            row = get_feedback_row_or_404(con, feedback_id)
            public = feedback_public_dict(row, include_internal=False)
            insert_audit(con, "feedback", feedback_id, "api_submit_feedback", None, public, req.submitter_name)
            con.commit()
            return public
        except sqlite3.OperationalError as exc:
            raise http_error_from_exception(exc)
        finally:
            con.close()


@app.get("/api/admin/feedback")
def list_admin_feedback(
    feedback_type: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> Dict[str, Any]:
    con = connect()
    try:
        clauses: List[str] = []
        params: List[Any] = []
        if feedback_type and feedback_type != "all":
            ft = feedback_type.strip().lower()
            if ft not in ALLOWED_FEEDBACK_TYPES:
                raise HTTPException(status_code=400, detail="feedback_type must be bug or idea")
            clauses.append("feedback_type = ?")
            params.append(ft)
        if status and status != "all":
            st = status.strip().lower()
            if st not in ALLOWED_FEEDBACK_STATUS:
                raise HTTPException(status_code=400, detail="invalid feedback status")
            clauses.append("status = ?")
            params.append(st)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = con.execute(
            f"""
            SELECT *
              FROM feedback_entries
              {where}
             ORDER BY created_at_utc DESC, id DESC
             LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    finally:
        con.close()
    return {"results": [feedback_public_dict(r, include_internal=True) for r in rows], "limit": limit, "offset": offset}


@app.get("/api/admin/feedback/{feedback_id}")
def get_admin_feedback(feedback_id: int) -> Dict[str, Any]:
    con = connect()
    try:
        row = get_feedback_row_or_404(con, feedback_id)
        return feedback_public_dict(row, include_internal=True)
    finally:
        con.close()


@app.patch("/api/admin/feedback/{feedback_id}")
def patch_feedback(feedback_id: int, req: FeedbackPatch) -> Dict[str, Any]:
    with WRITE_LOCK:
        con = connect_write()
        try:
            old = get_feedback_row_or_404(con, feedback_id)
            old_public = feedback_public_dict(old, include_internal=True)
            patch = req.dict(exclude_unset=True)
            actor = str(patch.pop("actor", "website-admin") or "website-admin")
            status = patch.get("status")
            if status is None:
                status = old["status"]
            internal_note = patch.get("internal_note")
            if internal_note is None:
                internal_note = old["internal_note"] or ""
            reviewed_at = old["reviewed_at_utc"]
            reviewed_by = old["reviewed_by"]
            if status != old["status"] or "internal_note" in patch:
                reviewed_at = dbmod.utc_now()
                reviewed_by = actor
            now = dbmod.utc_now()
            con.execute(
                """
                UPDATE feedback_entries
                   SET status = ?, internal_note = ?, reviewed_at_utc = ?, reviewed_by = ?, updated_at_utc = ?
                 WHERE id = ?
                """,
                (status, internal_note, reviewed_at, reviewed_by, now, feedback_id),
            )
            row = get_feedback_row_or_404(con, feedback_id)
            new_public = feedback_public_dict(row, include_internal=True)
            insert_audit(con, "feedback", feedback_id, "api_patch_feedback", old_public, new_public, actor)
            con.commit()
            return new_public
        except sqlite3.OperationalError as exc:
            raise http_error_from_exception(exc)
        finally:
            con.close()


@app.get("/api/admin/pois")
def list_admin_pois(
    body_name: Optional[str] = None,
    system_id: Optional[int] = None,
    review_status: Optional[str] = None,
    public_only: Optional[bool] = None,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> Dict[str, Any]:
    con = connect()
    try:
        clauses: List[str] = []
        params: List[Any] = []
        if body_name:
            clauses.append("lower(b.name) LIKE lower(?)")
            params.append(f"%{body_name.strip()}%")
        if system_id is not None:
            clauses.append("b.system_id = ?")
            params.append(system_id)
        if review_status:
            clauses.append("p.review_status = ?")
            params.append(review_status.strip().lower())
        if public_only is not None:
            clauses.append("p.is_public = ?")
            params.append(1 if public_only else 0)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = con.execute(
            f"""
            SELECT p.*, b.name AS body_name, b.system_id, s.name AS system_name
              FROM body_pois p
              JOIN bodies b ON b.id = p.body_id
              JOIN systems s ON s.id = b.system_id
              {where}
             ORDER BY s.name, b.name, lower(p.name)
             LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    finally:
        con.close()
    return {"results": [poi_public_dict(r) for r in rows], "limit": limit, "offset": offset}


@app.post("/api/bodies/{body_id}/pois/submit")
def submit_public_poi(body_id: int, req: PoiCreate) -> Dict[str, Any]:
    """Public POI submission. Saved for review and hidden until approved."""
    if not PUBLIC_POI_SUBMISSIONS_ENABLED:
        raise HTTPException(status_code=403, detail="Public POI submissions are currently disabled")
    with WRITE_LOCK:
        con = connect_write()
        try:
            get_body_row_or_404(con, body_id)
            submitter = req.submitter_name.strip() or req.actor.strip() or "public"
            if len(submitter) < 2:
                raise HTTPException(status_code=400, detail="submitter_name is required")
            now = dbmod.utc_now()
            cur = con.execute(
                """
                INSERT INTO body_pois(body_id, name, lat, lon, description, is_public, review_status, submitter_name, created_at_utc, updated_at_utc, created_by, updated_by)
                VALUES (?, ?, ?, ?, ?, 0, 'new', ?, ?, ?, ?, ?)
                """,
                (body_id, req.name.strip(), req.lat, req.lon, req.description.strip(), submitter, now, now, submitter, submitter),
            )
            poi_id = int(cur.lastrowid)
            row = get_poi_row_or_404(con, poi_id)
            insert_audit(con, "poi", poi_id, "api_submit_public_poi", None, poi_public_dict(row), submitter)
            con.commit()
            return poi_public_dict(row)
        except sqlite3.OperationalError as exc:
            raise http_error_from_exception(exc)
        finally:
            con.close()


@app.post("/api/admin/bodies/{body_id}/pois")
def create_poi(body_id: int, req: PoiCreate) -> Dict[str, Any]:
    with WRITE_LOCK:
        con = connect_write()
        try:
            get_body_row_or_404(con, body_id)
            now = dbmod.utc_now()
            cur = con.execute(
                """
                INSERT INTO body_pois(body_id, name, lat, lon, description, is_public, review_status, submitter_name, reviewed_at_utc, reviewed_by, source, source_id, source_url, source_label, created_at_utc, updated_at_utc, created_by, updated_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (body_id, req.name.strip(), req.lat, req.lon, req.description.strip(), 1 if req.is_public else 0, req.review_status, req.submitter_name.strip(), now if req.review_status == "approved" else None, req.actor if req.review_status == "approved" else None, req.source.strip(), req.source_id.strip(), req.source_url.strip(), req.source_label.strip(), now, now, req.actor, req.actor),
            )
            poi_id = int(cur.lastrowid)
            row = get_poi_row_or_404(con, poi_id)
            insert_audit(con, "poi", poi_id, "api_create_poi", None, poi_public_dict(row), req.actor)
            con.commit()
            return poi_public_dict(row)
        finally:
            con.close()


@app.patch("/api/admin/pois/{poi_id}")
def patch_poi(poi_id: int, req: PoiPatch) -> Dict[str, Any]:
    with WRITE_LOCK:
        con = connect_write()
        try:
            old = get_poi_row_or_404(con, poi_id)
            values = row_to_dict(old)
            patch = req.dict(exclude_unset=True)
            actor = str(patch.pop("actor", "website-admin") or "website-admin")
            for key in ("name", "description", "source", "source_id", "source_url", "source_label"):
                if key in patch and patch[key] is not None:
                    patch[key] = str(patch[key]).strip()
            if "lat" in patch and patch["lat"] is not None and (patch["lat"] < -90 or patch["lat"] > 90):
                raise HTTPException(status_code=400, detail="lat must be between -90 and 90")
            if "lon" in patch and patch["lon"] is not None and (patch["lon"] < -180 or patch["lon"] > 180):
                raise HTTPException(status_code=400, detail="lon must be between -180 and 180")
            if "review_status" in patch and patch["review_status"] is not None:
                status = str(patch["review_status"]).strip().lower()
                if status not in ALLOWED_REVIEW and status != "hidden":
                    raise HTTPException(status_code=400, detail="invalid POI review_status")
                patch["review_status"] = status
            for key, val in patch.items():
                if key in {"name", "lat", "lon", "description", "is_public", "review_status", "submitter_name", "source", "source_id", "source_url", "source_label"}:
                    values[key] = val
            now = dbmod.utc_now()
            reviewed_at = values.get("reviewed_at_utc")
            reviewed_by = values.get("reviewed_by")
            if values.get("review_status") in {"approved", "rejected", "hidden"}:
                reviewed_at = now
                reviewed_by = actor
            con.execute(
                """
                UPDATE body_pois
                   SET name = ?, lat = ?, lon = ?, description = ?, is_public = ?, review_status = ?, submitter_name = ?, reviewed_at_utc = ?, reviewed_by = ?, source = ?, source_id = ?, source_url = ?, source_label = ?, updated_at_utc = ?, updated_by = ?
                 WHERE id = ?
                """,
                (values["name"], values["lat"], values["lon"], values.get("description") or "", 1 if values.get("is_public") else 0, values.get("review_status") or "approved", values.get("submitter_name") or "", reviewed_at, reviewed_by, values.get("source") or "", values.get("source_id") or "", values.get("source_url") or "", values.get("source_label") or "", now, actor, poi_id),
            )
            row = get_poi_row_or_404(con, poi_id)
            insert_audit(con, "poi", poi_id, "api_patch_poi", poi_public_dict(old), poi_public_dict(row), actor)
            con.commit()
            return poi_public_dict(row)
        finally:
            con.close()


@app.delete("/api/admin/pois/{poi_id}")
def delete_poi(poi_id: int, actor: str = "website-admin") -> Dict[str, Any]:
    with WRITE_LOCK:
        con = connect_write()
        try:
            row = get_poi_row_or_404(con, poi_id)
            old = poi_public_dict(row)
            con.execute("DELETE FROM body_pois WHERE id = ?", (poi_id,))
            insert_audit(con, "poi", poi_id, "api_delete_poi", old, None, actor)
            con.commit()
            return {"deleted": True, "poi_id": poi_id}
        finally:
            con.close()


@app.get("/api/admin/observations")
def list_observations(
    status: Optional[str] = Query(None, description="new/approved/rejected/needs_check/corrected"),
    body_id: Optional[int] = None,
    body_name: Optional[str] = None,
    system_id: Optional[int] = None,
    system_name: Optional[str] = None,
    observer_name: Optional[str] = None,
    automation: Optional[str] = Query(None, description="auto review filter"),
    min_body_non_rejected_observations: int = Query(0, ge=0, le=1000),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> Dict[str, Any]:
    con = connect()
    try:
        clauses = []
        params: List[Any] = []
        if status and str(status).strip().lower() != "all":
            clauses.append("o.review_status = ?")
            params.append(status)
        if body_id is not None:
            clauses.append("o.body_id = ?")
            params.append(body_id)
        if body_name:
            clauses.append("lower(b.name) LIKE lower(?)")
            params.append(f"%{body_name.strip()}%")
        if system_id is not None:
            clauses.append("o.system_id = ?")
            params.append(system_id)
        if system_name:
            clauses.append("lower(s.name) LIKE lower(?)")
            params.append(f"%{system_name.strip()}%")
        if observer_name:
            clauses.append("lower(coalesce(o.observer_name, '')) LIKE lower(?)")
            params.append(f"%{observer_name.strip()}%")
        automation_filter = (automation or "").strip().lower()
        if automation_filter and automation_filter != "all":
            if automation_filter == "unanalysed":
                clauses.append("(o.auto_review_status IS NULL OR o.auto_review_status = '')")
            elif automation_filter == "large_residual":
                clauses.append(
                    "((o.auto_review_residual_altitude_deg IS NOT NULL AND abs(o.auto_review_residual_altitude_deg) > COALESCE(o.auto_review_threshold_deg, 3.0)) "
                    "OR (o.auto_review_residual_heading_deg IS NOT NULL AND abs(o.auto_review_residual_heading_deg) > COALESCE(o.auto_review_heading_threshold_deg, 12.0)))"
                )
            else:
                clauses.append("o.auto_review_status = ?")
                params.append(automation_filter)
        if min_body_non_rejected_observations > 0:
            clauses.append("COALESCE(body_obs.non_rejected_observations, 0) >= ?")
            params.append(int(min_body_non_rejected_observations))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = con.execute(
            f"""
            SELECT o.*, s.name AS system_name, b.name AS body_name,
                   COALESCE(body_obs.non_rejected_observations, 0) AS body_non_rejected_observation_count,
                   af.id AS approved_fit_id,
                   afo.altitude_error_deg AS approved_altitude_error_deg,
                   afo.heading_error_deg AS approved_heading_error_deg,
                   afo.effective_weight AS approved_effective_weight,
                   pf.id AS provisional_fit_id,
                   pfo.altitude_error_deg AS provisional_altitude_error_deg,
                   pfo.heading_error_deg AS provisional_heading_error_deg,
                   pfo.effective_weight AS provisional_effective_weight
              FROM observations o
              JOIN systems s ON s.id = o.system_id
              JOIN bodies b ON b.id = o.body_id
              LEFT JOIN (
                    SELECT body_id, COUNT(*) AS non_rejected_observations
                      FROM observations
                     WHERE review_status <> 'rejected'
                     GROUP BY body_id
              ) body_obs ON body_obs.body_id = o.body_id
              LEFT JOIN fits af ON af.id = (
                    SELECT id FROM fits
                     WHERE body_id = o.body_id
                       AND fit_mode = 'approved'
                       AND is_active = 1
                       AND fit_status = 'ok'
                     ORDER BY id DESC LIMIT 1
              )
              LEFT JOIN fit_observations afo ON afo.fit_id = af.id AND afo.observation_id = o.id
              LEFT JOIN fits pf ON pf.id = (
                    SELECT id FROM fits
                     WHERE body_id = o.body_id
                       AND fit_mode = 'provisional'
                       AND is_active = 1
                       AND fit_status = 'ok'
                     ORDER BY id DESC LIMIT 1
              )
              LEFT JOIN fit_observations pfo ON pfo.fit_id = pf.id AND pfo.observation_id = o.id
              {where}
             ORDER BY o.created_at_utc DESC, o.id DESC LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    finally:
        con.close()
    return {"results": [observation_public_dict(r) for r in rows], "limit": limit, "offset": offset}


@app.post("/api/admin/observations/automation/analyze")
def analyze_observation_automation_batch(
    status: Optional[str] = Query("new"),
    body_id: Optional[int] = None,
    body_name: Optional[str] = None,
    system_id: Optional[int] = None,
    system_name: Optional[str] = None,
    observer_name: Optional[str] = None,
    limit: int = Query(100, ge=1, le=1000),
    actor: str = Query("automation"),
) -> Dict[str, Any]:
    """Analyse existing observations and store shadow/candidate decisions.

    This is an admin/reviewer helper.  It does not change observation
    review_status; it only fills the auto_review_* columns and audit log.
    """
    max_limit = min(int(limit), max(1, AUTOMATION_BATCH_LIMIT))
    with WRITE_LOCK:
        con = connect_write()
        try:
            clauses = []
            params: List[Any] = []
            if status and str(status).strip().lower() != "all":
                clauses.append("o.review_status = ?")
                params.append(str(status).strip().lower())
            if body_id is not None:
                clauses.append("o.body_id = ?")
                params.append(body_id)
            if body_name:
                clauses.append("lower(b.name) LIKE lower(?)")
                params.append(f"%{body_name.strip()}%")
            if system_id is not None:
                clauses.append("o.system_id = ?")
                params.append(system_id)
            if system_name:
                clauses.append("lower(s.name) LIKE lower(?)")
                params.append(f"%{system_name.strip()}%")
            if observer_name:
                clauses.append("lower(coalesce(o.observer_name, '')) LIKE lower(?)")
                params.append(f"%{observer_name.strip()}%")
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            rows = con.execute(
                f"""
                SELECT o.id
                  FROM observations o
                  JOIN systems s ON s.id = o.system_id
                  JOIN bodies b ON b.id = o.body_id
                  {where}
                 ORDER BY o.created_at_utc DESC, o.id DESC
                 LIMIT ?
                """,
                params + [max_limit],
            ).fetchall()
            decisions: List[Dict[str, Any]] = []
            counts: Dict[str, int] = {}
            for r in rows:
                try:
                    calculate_and_store_observation_spacing(con, int(r["id"]))
                    decision = evaluate_observation_automation(con, int(r["id"]), persist=True, actor=actor or "automation")
                except Exception as exc:
                    decision = {"observation_id": int(r["id"]), "auto_review_status": "blocked", "auto_review_reason": str(exc)}
                decisions.append(decision)
                key = str(decision.get("auto_review_status") or "unknown")
                counts[key] = counts.get(key, 0) + 1
            con.commit()
            return {
                "analysed": len(decisions),
                "limit": max_limit,
                "mode": automation_mode(),
                "status_counts": counts,
                "results": decisions,
            }
        finally:
            con.close()


@app.get("/api/admin/observations/{observation_id}")
def get_admin_observation(observation_id: int) -> Dict[str, Any]:
    con = connect()
    try:
        row = con.execute(
            """
            SELECT o.*, s.name AS system_name, b.name AS body_name
              FROM observations o JOIN systems s ON s.id = o.system_id JOIN bodies b ON b.id = o.body_id
             WHERE o.id = ?
            """,
            (observation_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Observation not found")
        return observation_public_dict(row)
    finally:
        con.close()


@app.patch("/api/admin/observations/{observation_id}")
def patch_observation(observation_id: int, req: ObservationPatch) -> Dict[str, Any]:
    queue_approved_refit_body_id: Optional[int] = None
    response: Dict[str, Any]
    with WRITE_LOCK:
        con = connect_write()
        try:
            old = con.execute(
                """
                SELECT o.*, s.name AS system_name, b.name AS body_name
                  FROM observations o JOIN systems s ON s.id = o.system_id JOIN bodies b ON b.id = o.body_id
                 WHERE o.id = ?
                """,
                (observation_id,),
            ).fetchone()
            if not old:
                raise HTTPException(status_code=404, detail="Observation not found")
            values = row_to_dict(old)
            patch = req.dict(exclude_unset=True)
            if "timestamp_utc" in patch:
                patch["timestamp_utc"] = model.format_utc(model.parse_utc(str(patch["timestamp_utc"])))
            if "observation" in patch:
                patch["observation"] = str(patch["observation"]).strip().lower()
                if patch["observation"] not in ALLOWED_OBSERVATIONS:
                    raise HTTPException(status_code=400, detail="unsupported observation type")
            if "quality" in patch:
                patch["quality"] = str(patch["quality"]).strip().lower()
                if patch["quality"] not in ALLOWED_QUALITY:
                    raise HTTPException(status_code=400, detail="quality must be high, medium, or low")
            if "review_status" in patch:
                patch["review_status"] = str(patch["review_status"]).strip().lower()
                if patch["review_status"] not in ALLOWED_REVIEW:
                    raise HTTPException(status_code=400, detail="invalid review_status")
            for key, val in patch.items():
                values[key] = val
            if values["lat"] < -90 or values["lat"] > 90 or values["lon"] < -180 or values["lon"] > 180:
                raise HTTPException(status_code=400, detail="lat/lon out of range")
            if values.get("heading") is not None and (values["heading"] < 0 or values["heading"] >= 360):
                raise HTTPException(status_code=400, detail="heading out of range")
            if values["observation"] in {"elevation", "altitude", "sun_altitude", "alt"} and values.get("elevation") is None:
                raise HTTPException(status_code=400, detail="Elevation observations need an elevation value")
            new_hash = dbmod.observation_hash(int(values["system_id"]), int(values["body_id"]), values)
            con.execute(
                """
                UPDATE observations
                   SET obs_hash = ?, observer_name = ?, timestamp_utc = ?, lat = ?, lon = ?, observation = ?,
                       elevation = ?, heading = ?, quality = ?, note = ?, review_status = ?, updated_at_utc = ?
                 WHERE id = ?
                """,
                (new_hash, values.get("observer_name"), values["timestamp_utc"], values["lat"], values["lon"], values["observation"],
                 values.get("elevation"), values.get("heading"), values.get("quality"), values.get("note"), values.get("review_status"),
                 dbmod.utc_now(), observation_id),
            )
            row = con.execute(
                """
                SELECT o.*, s.name AS system_name, b.name AS body_name
                  FROM observations o JOIN systems s ON s.id = o.system_id JOIN bodies b ON b.id = o.body_id
                 WHERE o.id = ?
                """,
                (observation_id,),
            ).fetchone()
            calculate_and_store_observation_spacing(con, int(observation_id))
            row = con.execute(
                """
                SELECT o.*, s.name AS system_name, b.name AS body_name
                  FROM observations o JOIN systems s ON s.id = o.system_id JOIN bodies b ON b.id = o.body_id
                 WHERE o.id = ?
                """,
                (observation_id,),
            ).fetchone()
            insert_audit(con, "observation", observation_id, "api_patch_observation", observation_public_dict(old), observation_public_dict(row), "api-admin")
            try:
                evaluate_observation_automation(con, int(observation_id), persist=True, actor="automation")
            except Exception:
                pass
            if str(old["review_status"]) != "approved" and str(row["review_status"]) == "approved":
                queue_approved_refit_body_id = int(row["body_id"])
            con.commit()
            refreshed = con.execute(
                """
                SELECT o.*, s.name AS system_name, b.name AS body_name
                  FROM observations o JOIN systems s ON s.id = o.system_id JOIN bodies b ON b.id = o.body_id
                 WHERE o.id = ?
                """,
                (observation_id,),
            ).fetchone()
            response = observation_public_dict(refreshed)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail=f"Patch conflicts with an existing observation: {exc}")
        finally:
            con.close()
    if queue_approved_refit_body_id is not None:
        try:
            response["approved_refit_job"] = enqueue_approved_refit_after_approval(queue_approved_refit_body_id, "api-admin")
        except Exception as exc:
            response["approved_refit_job"] = {"queued": False, "reason": "queue_failed", "error": str(exc)}
    return response


@app.post("/api/admin/observations/{observation_id}/review")
def set_observation_review(observation_id: int, req: ReviewStatusUpdate) -> Dict[str, Any]:
    queue_approved_refit_body_id: Optional[int] = None
    response: Dict[str, Any]
    with WRITE_LOCK:
        con = connect_write()
        try:
            old = con.execute("SELECT * FROM observations WHERE id = ?", (observation_id,)).fetchone()
            if not old:
                raise HTTPException(status_code=404, detail="Observation not found")
            con.execute("UPDATE observations SET review_status = ?, updated_at_utc = ? WHERE id = ?", (req.review_status, dbmod.utc_now(), observation_id))
            row = con.execute(
                """
                SELECT o.*, s.name AS system_name, b.name AS body_name
                  FROM observations o JOIN systems s ON s.id = o.system_id JOIN bodies b ON b.id = o.body_id
                 WHERE o.id = ?
                """,
                (observation_id,),
            ).fetchone()
            insert_audit(con, "observation", observation_id, f"set_review_{req.review_status}", row_to_dict(old), observation_public_dict(row), req.actor)
            if str(old["review_status"]) != "approved" and str(row["review_status"]) == "approved":
                queue_approved_refit_body_id = int(row["body_id"])
            con.commit()
            response = observation_public_dict(row)
        finally:
            con.close()
    if queue_approved_refit_body_id is not None:
        try:
            response["approved_refit_job"] = enqueue_approved_refit_after_approval(queue_approved_refit_body_id, req.actor)
        except Exception as exc:
            response["approved_refit_job"] = {"queued": False, "reason": "queue_failed", "error": str(exc)}
    return response


@app.post("/api/admin/bodies/{body_id}/refit")
def refit_body(body_id: int, req: RefitRequest) -> Dict[str, Any]:
    con = connect()
    try:
        body = get_body_row_or_404(con, body_id)
        system_name = body["system_name"]
        body_name = body["name"]
        if req.illumination_source_star_name is not None:
            with WRITE_LOCK:
                begin_write_transaction(con)
                dbmod.set_body_illumination_source(con, body_id, req.illumination_source_star_name, req.actor or "api-admin")
                con.commit()
    finally:
        con.close()

    if req.background:
        return enqueue_fit_job(
            body_id,
            include_unreviewed=bool(req.include_unreviewed),
            use_heading=bool(req.use_heading),
            time_weighting=bool(req.time_weighting),
            time_half_life_hours=float(req.time_half_life_hours),
            force_refit=bool(req.force_refit),
            reason="admin_refit",
            actor=req.actor or "api-admin",
        )

    try:
        with WRITE_LOCK:
            fit_id = dbmod.fit_body(DB_PATH, system_name, body_name, req.use_heading, req.time_weighting, req.time_half_life_hours, req.include_unreviewed, force_refit=req.force_refit)
    except Exception as exc:
        raise http_error_from_exception(exc)
    con = connect()
    try:
        fit = con.execute("SELECT * FROM fits WHERE id = ?", (fit_id,)).fetchone()
    finally:
        con.close()
    return row_to_dict(fit)


@app.get("/api/admin/bodies/{body_id}/fit-jobs")
def body_fit_jobs(body_id: int, limit: int = Query(5, ge=1, le=25)) -> Dict[str, Any]:
    con = connect()
    try:
        get_body_row_or_404(con, body_id)
        rows = con.execute(
            """
            SELECT * FROM background_fit_jobs
             WHERE body_id = ?
             ORDER BY id DESC LIMIT ?
            """,
            (body_id, limit),
        ).fetchall()
    finally:
        con.close()
    return {"results": [row_to_dict(r) for r in rows]}


@app.delete("/api/admin/observations/{observation_id}")
def delete_observation(observation_id: int, actor: str = "api-admin") -> Dict[str, Any]:
    """Hard-delete an observation. Prefer review_status='rejected' for traceability."""
    with WRITE_LOCK:
        con = connect_write()
        try:
            row = con.execute("SELECT * FROM observations WHERE id = ?", (observation_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Observation not found")
            old = row_to_dict(row)
            con.execute("DELETE FROM observations WHERE id = ?", (observation_id,))
            insert_audit(con, "observation", observation_id, "api_delete_observation", old, None, actor)
            con.commit()
            return {"deleted": True, "observation_id": observation_id}
        finally:
            con.close()


@app.get("/api/admin/audit")
def list_audit_log(
    entity_type: Optional[str] = None,
    entity_id: Optional[int] = None,
    actor: Optional[str] = None,
    action: Optional[str] = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> Dict[str, Any]:
    con = connect()
    try:
        clauses = []
        params: List[Any] = []
        if entity_type:
            clauses.append("entity_type = ?")
            params.append(entity_type.strip())
        if entity_id is not None:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        if actor:
            clauses.append("lower(actor) LIKE lower(?)")
            params.append(f"%{actor.strip()}%")
        if action:
            clauses.append("lower(action) LIKE lower(?)")
            params.append(f"%{action.strip()}%")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = con.execute(
            f"""
            SELECT id, entity_type, entity_id, action, old_json, new_json, created_at_utc, actor
              FROM audit_log
              {where}
             ORDER BY created_at_utc DESC, id DESC
             LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
        results = []
        for row in rows:
            item = row_to_dict(row)
            for key in ("old_json", "new_json"):
                raw = item.get(key)
                if raw:
                    try:
                        item[key.replace("_json", "")] = json.loads(raw)
                    except Exception:
                        item[key.replace("_json", "")] = raw
                else:
                    item[key.replace("_json", "")] = None
            results.append(item)
        return {"results": results, "limit": limit, "offset": offset}
    finally:
        con.close()
