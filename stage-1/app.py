import os
import json
import hashlib
import re
from typing import List, Optional, Dict, Any
from fastapi import FastAPI, Request, Response, Header, Query, HTTPException
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, field_validator, model_validator

import db

app = FastAPI(title="Exposure Service")

# -------------------------------------------------------------------------
# Startup & Shutdown
# -------------------------------------------------------------------------
@app.on_event("startup")
def startup_event():
    db.init_db()

# -------------------------------------------------------------------------
# Regex & Validation Helpers
# -------------------------------------------------------------------------
RE_PACKAGE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
RE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
RE_VERSION = re.compile(r"^(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})$")

def validate_package(v: str) -> str:
    if not RE_PACKAGE.match(v):
        raise ValueError("Invalid package format")
    return v

def validate_id(v: str) -> str:
    if not RE_ID.match(v):
        raise ValueError("Invalid ID format")
    return v

def validate_version(v: str) -> str:
    if not RE_VERSION.match(v):
        raise ValueError("Invalid version format")
    return v

def parse_version(v: str) -> List[int]:
    return [int(x) for x in v.split(".")]

def compare_versions(v1: str, v2: str) -> int:
    c1 = parse_version(v1)
    c2 = parse_version(v2)
    if c1 < c2:
        return -1
    elif c1 > c2:
        return 1
    return 0

def version_in_range(v: str, introduced: Optional[str], fixed: Optional[str]) -> bool:
    if introduced is not None:
        if compare_versions(v, introduced) < 0:
            return False
    if fixed is not None:
        if compare_versions(v, fixed) >= 0:
            return False
    return True

# -------------------------------------------------------------------------
# Error Responses & Exception Handlers
# -------------------------------------------------------------------------
def error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}}
    )

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and "error" in detail:
        return JSONResponse(status_code=exc.status_code, content=detail)
    code_str = "error"
    if exc.status_code == 401:
        code_str = "unauthenticated"
    elif exc.status_code == 403:
        code_str = "forbidden"
    elif exc.status_code == 404:
        code_str = "not_found"
    elif exc.status_code == 409:
        code_str = "conflict"
    elif exc.status_code == 422:
        code_str = "validation_failed"
    return error_response(exc.status_code, code_str, str(detail))

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return error_response(422, "validation_failed", str(exc))

@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    return error_response(500, "internal_error", f"{type(exc).__name__}: {exc}")

# -------------------------------------------------------------------------
# Middleware / Auth / Request Pipeline
# -------------------------------------------------------------------------
def authenticate_caller(authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing authorization header")
    parts = authorization.split(" ")
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=401, detail="Invalid authorization header format")
    token = parts[1]
    
    with db.get_connection() as conn:
        row = conn.execute("SELECT caller_id, role, team_id FROM tokens WHERE token = ?", (token,)).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="Unknown token")
        return {
            "caller_id": row["caller_id"],
            "role": row["role"],
            "team_id": row["team_id"],
            "token": token
        }

# -------------------------------------------------------------------------
# Health
# -------------------------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok"}

# -------------------------------------------------------------------------
# Helper: Idempotency & State / Day Check
# -------------------------------------------------------------------------
def check_idempotency_and_day(conn, caller_id: str, idempotency_key: Optional[str], method_path: str, body_bytes: bytes, request_day: Optional[int]):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Missing Idempotency-Key")
    if len(idempotency_key) < 1 or len(idempotency_key) > 200:
        raise HTTPException(status_code=422, detail="Invalid Idempotency-Key length")
    
    body_hash = hashlib.sha256(body_bytes).hexdigest()
    
    row = conn.execute(
        "SELECT method_path, request_body_hash, response_status, response_body FROM idempotency_store WHERE caller_id = ? AND idempotency_key = ?",
        (caller_id, idempotency_key)
    ).fetchone()
    
    if row:
        if row["method_path"] != method_path or row["request_body_hash"] != body_hash:
            raise HTTPException(status_code=409, detail="idempotency_key_reuse")
        resp_status = row["response_status"]
        resp_body = json.loads(row["response_body"]) if row["response_body"] else None
        return True, resp_status, resp_body

    if request_day is not None:
        highest_day = db.get_highest_accepted_day(conn)
        if request_day < highest_day:
            raise HTTPException(status_code=409, detail="stale_time")

    return False, 0, None

def save_idempotency(conn, caller_id: str, idempotency_key: str, method_path: str, body_bytes: bytes, status_code: int, response_data: Any):
    if not idempotency_key:
        return
    body_hash = hashlib.sha256(body_bytes).hexdigest()
    resp_body_str = json.dumps(response_data) if response_data is not None else None
    conn.execute(
        "INSERT OR REPLACE INTO idempotency_store (caller_id, idempotency_key, method_path, request_body_hash, response_status, response_body) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (caller_id, idempotency_key, method_path, body_hash, status_code, resp_body_str)
    )

def update_highest_day_if_success(conn, day: Optional[int], status_code: int):
    if day is not None and status_code in (200, 201):
        current_highest = db.get_highest_accepted_day(conn)
        if day > current_highest:
            db.set_highest_accepted_day(conn, day)

# -------------------------------------------------------------------------
# Recalculate / Expose / Risk engine helpers
# -------------------------------------------------------------------------
def get_deployment_packages_at_day(conn, deployment_id: str, day: int) -> List[Dict[str, str]]:
    row = conn.execute(
        "SELECT packages FROM scans WHERE deployment_id = ? AND day <= ? ORDER BY day DESC LIMIT 1",
        (deployment_id, day)
    ).fetchone()
    if not row:
        return []
    return json.loads(row["packages"])

def get_deployment_criticality_windows_at_day(conn, deployment_id: str, day: int):
    row = conn.execute(
        "SELECT criticality, windows FROM deployment_changes WHERE deployment_id = ? AND day <= ? ORDER BY day DESC LIMIT 1",
        (deployment_id, day)
    ).fetchone()
    if row:
        return row["criticality"], json.loads(row["windows"])
    
    row2 = conn.execute(
        "SELECT criticality, windows FROM deployments WHERE deployment_id = ?",
        (deployment_id,)
    ).fetchone()
    if row2:
        return row2["criticality"], json.loads(row2["windows"])
    return 3, [0]

def compute_fix_by(opened_day: int, severity: int) -> int:
    if severity >= 90:
        return opened_day + 7
    elif severity >= 70:
        return opened_day + 30
    elif severity >= 40:
        return opened_day + 90
    else:
        return opened_day + 180

# -------------------------------------------------------------------------
# Test Endpoints: Reset & Import / Export
# -------------------------------------------------------------------------
class ResetTeam(BaseModel):
    team_id: str
    token: str

    @field_validator("team_id")
    def val_team_id(cls, v):
        return validate_id(v)

class ResetRequest(BaseModel):
    teams: List[ResetTeam]
    deployments: List[Dict[str, Any]]
    feed_token: str
    scanner_token: str
    ops_token: str

    @model_validator(mode="before")
    def validate_extra_fields(cls, values):
        allowed = {"teams", "deployments", "feed_token", "scanner_token", "ops_token"}
        if isinstance(values, dict):
            for k in values.keys():
                if k not in allowed:
                    raise ValueError(f"Extra field not allowed: {k}")
        return values

@app.post("/_test/reset")
async def test_reset(request: Request):
    try:
        body = await request.json()
    except Exception:
        return error_response(422, "validation_failed", "Invalid JSON body")
    
    try:
        parsed = ResetRequest(**body)
    except Exception as e:
        return error_response(422, "validation_failed", str(e))
    
    with db._db_lock:
        with db.get_connection() as conn:
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.execute("DELETE FROM state_meta")
            conn.execute("DELETE FROM tokens")
            conn.execute("DELETE FROM token_history")
            conn.execute("DELETE FROM teams")
            conn.execute("DELETE FROM deployments")
            conn.execute("DELETE FROM deployment_changes")
            conn.execute("DELETE FROM releases")
            conn.execute("DELETE FROM advisories")
            conn.execute("DELETE FROM scans")
            conn.execute("DELETE FROM exposures")
            conn.execute("DELETE FROM plans")
            conn.execute("DELETE FROM idempotency_store")
            
            team_ids = set()
            for t in parsed.teams:
                if t.team_id in team_ids:
                    return error_response(422, "validation_failed", "Duplicate team_id in reset")
                team_ids.add(t.team_id)
                conn.execute("INSERT INTO teams (team_id, token) VALUES (?, ?)", (t.team_id, t.token))
                conn.execute("INSERT INTO tokens (token, caller_id, role, team_id) VALUES (?, ?, 'team', ?)", (t.token, t.team_id, t.team_id))
                conn.execute("INSERT INTO token_history (token) VALUES (?)", (t.token,))

            for role_name, token_val in [("feed", parsed.feed_token), ("scanner", parsed.scanner_token), ("ops", parsed.ops_token)]:
                conn.execute("INSERT INTO tokens (token, caller_id, role, team_id) VALUES (?, ?, ?, NULL)", (token_val, role_name, role_name))
                conn.execute("INSERT INTO token_history (token) VALUES (?)", (token_val,))

            dep_ids = set()
            for d in parsed.deployments:
                dep_id = d.get("deployment_id")
                team_id = d.get("team_id")
                criticality = d.get("criticality")
                windows = d.get("windows")
                
                if not dep_id or not team_id or criticality is None or windows is None:
                    return error_response(422, "validation_failed", "Missing deployment field")
                validate_id(dep_id)
                validate_id(team_id)
                if team_id not in team_ids:
                    return error_response(422, "validation_failed", "Deployment team_id not found")
                if not (1 <= criticality <= 5):
                    return error_response(422, "validation_failed", "Criticality out of range")
                if not isinstance(windows, list) or len(windows) == 0:
                    return error_response(422, "validation_failed", "Windows must be non-empty list")
                for w in windows:
                    if not isinstance(w, int) or not (0 <= w <= 6):
                        return error_response(422, "validation_failed", "Window invalid")
                if len(set(windows)) != len(windows):
                    return error_response(422, "validation_failed", "Windows must be distinct")
                
                if dep_id in dep_ids:
                    return error_response(422, "validation_failed", "Duplicate deployment_id")
                dep_ids.add(dep_id)

                conn.execute(
                    "INSERT INTO deployments (deployment_id, team_id, criticality, windows, last_scan_day) VALUES (?, ?, ?, ?, NULL)",
                    (dep_id, team_id, criticality, json.dumps(windows))
                )
                conn.execute(
                    "INSERT INTO deployment_changes (deployment_id, day, criticality, windows) VALUES (?, 0, ?, ?)",
                    (dep_id, criticality, json.dumps(windows))
                )

            db.set_highest_accepted_day(conn, 0)
            conn.commit()
            conn.execute("PRAGMA foreign_keys = ON;")

    return Response(status_code=204)

@app.get("/_test/export")
def test_export():
    with db.get_connection() as conn:
        state_meta = [dict(row) for row in conn.execute("SELECT * FROM state_meta").fetchall()]
        tokens = [dict(row) for row in conn.execute("SELECT * FROM tokens").fetchall()]
        token_history = [dict(row) for row in conn.execute("SELECT * FROM token_history").fetchall()]
        teams = [dict(row) for row in conn.execute("SELECT * FROM teams").fetchall()]
        deployments = [dict(row) for row in conn.execute("SELECT * FROM deployments").fetchall()]
        deployment_changes = [dict(row) for row in conn.execute("SELECT * FROM deployment_changes").fetchall()]
        releases = [dict(row) for row in conn.execute("SELECT * FROM releases").fetchall()]
        advisories = [dict(row) for row in conn.execute("SELECT * FROM advisories").fetchall()]
        scans = [dict(row) for row in conn.execute("SELECT * FROM scans").fetchall()]
        exposures = [dict(row) for row in conn.execute("SELECT * FROM exposures").fetchall()]
        plans = [dict(row) for row in conn.execute("SELECT * FROM plans").fetchall()]
        idempotency_store = [dict(row) for row in conn.execute("SELECT * FROM idempotency_store").fetchall()]

    return {
        "state_meta": state_meta,
        "tokens": tokens,
        "token_history": token_history,
        "teams": teams,
        "deployments": deployments,
        "deployment_changes": deployment_changes,
        "releases": releases,
        "advisories": advisories,
        "scans": scans,
        "exposures": exposures,
        "plans": plans,
        "idempotency_store": idempotency_store
    }

@app.post("/_test/import")
async def test_import(request: Request):
    try:
        body = await request.json()
    except Exception:
        return error_response(422, "validation_failed", "Invalid JSON body")
    
    if not isinstance(body, dict) or not all(k in body for k in ["state_meta", "tokens", "token_history", "teams", "deployments", "deployment_changes", "releases", "advisories", "scans", "exposures", "plans", "idempotency_store"]):
        return error_response(422, "validation_failed", "Invalid export format")

    with db._db_lock:
        with db.get_connection() as conn:
            try:
                conn.execute("PRAGMA foreign_keys = OFF;")
                conn.execute("DELETE FROM state_meta")
                conn.execute("DELETE FROM tokens")
                conn.execute("DELETE FROM token_history")
                conn.execute("DELETE FROM teams")
                conn.execute("DELETE FROM deployments")
                conn.execute("DELETE FROM deployment_changes")
                conn.execute("DELETE FROM releases")
                conn.execute("DELETE FROM advisories")
                conn.execute("DELETE FROM scans")
                conn.execute("DELETE FROM exposures")
                conn.execute("DELETE FROM plans")
                conn.execute("DELETE FROM idempotency_store")

                for row in body["state_meta"]:
                    conn.execute("INSERT INTO state_meta (key, value) VALUES (?, ?)", (row["key"], row["value"]))
                for row in body["tokens"]:
                    conn.execute("INSERT INTO tokens (token, caller_id, role, team_id) VALUES (?, ?, ?, ?)", (row["token"], row["caller_id"], row["role"], row["team_id"]))
                for row in body["token_history"]:
                    conn.execute("INSERT INTO token_history (token) VALUES (?)", (row["token"],))
                for row in body["teams"]:
                    conn.execute("INSERT INTO teams (team_id, token) VALUES (?, ?)", (row["team_id"], row["token"]))
                for row in body["deployments"]:
                    conn.execute("INSERT INTO deployments (deployment_id, team_id, criticality, windows, last_scan_day) VALUES (?, ?, ?, ?, ?)", (row["deployment_id"], row["team_id"], row["criticality"], row["windows"], row["last_scan_day"]))
                for row in body["deployment_changes"]:
                    conn.execute("INSERT INTO deployment_changes (deployment_id, day, criticality, windows) VALUES (?, ?, ?, ?)", (row["deployment_id"], row["day"], row["criticality"], row["windows"]))
                for row in body["releases"]:
                    conn.execute("INSERT INTO releases (package, version, day) VALUES (?, ?, ?)", (row["package"], row["version"], row["day"]))
                for row in body["advisories"]:
                    conn.execute("INSERT INTO advisories (advisory_id, package, ranges, severity, likelihood, published_day, exploited_day) VALUES (?, ?, ?, ?, ?, ?, ?)", (row["advisory_id"], row["package"], row["ranges"], row["severity"], row["likelihood"], row["published_day"], row["exploited_day"]))
                for row in body["scans"]:
                    conn.execute("INSERT INTO scans (deployment_id, day, packages) VALUES (?, ?, ?)", (row["deployment_id"], row["day"], row["packages"]))
                for row in body["exposures"]:
                    conn.execute("INSERT INTO exposures (deployment_id, advisory_id, package, version, opened_day, closed_day, fix_by, exploited) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (row["deployment_id"], row["advisory_id"], row["package"], row["version"], row["opened_day"], row["closed_day"], row["fix_by"], row["exploited"]))
                for row in body["plans"]:
                    conn.execute("INSERT INTO plans (day, slots, upgrades) VALUES (?, ?, ?)", (row["day"], row["slots"], row["upgrades"]))
                for row in body["idempotency_store"]:
                    conn.execute("INSERT INTO idempotency_store (caller_id, idempotency_key, method_path, request_body_hash, response_status, response_body) VALUES (?, ?, ?, ?, ?, ?)", (row["caller_id"], row["idempotency_key"], row["method_path"], row["request_body_hash"], row["response_status"], row["response_body"]))

                conn.commit()
                conn.execute("PRAGMA foreign_keys = ON;")
            except Exception as e:
                conn.execute("PRAGMA foreign_keys = ON;")
                return error_response(422, "validation_failed", f"Import failed: {e}")

    return Response(status_code=204)

# -------------------------------------------------------------------------
# Tokens Endpoint (Ops)
# -------------------------------------------------------------------------
class TokenRequest(BaseModel):
    team_id: Optional[str] = None
    token: str
    day: int
    role: Optional[str] = None
    feed: Optional[bool] = None
    scanner: Optional[bool] = None

    @model_validator(mode="before")
    def validate_body(cls, values):
        if not isinstance(values, dict):
            raise ValueError("Invalid body")
        allowed = {"team_id", "token", "day", "role", "feed", "scanner"}
        for k in values.keys():
            if k not in allowed:
                raise ValueError(f"Extra field not allowed: {k}")
        return values

@app.post("/tokens")
async def post_tokens(request: Request, authorization: Optional[str] = Header(None), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    caller = authenticate_caller(authorization)
    if caller["role"] != "ops":
        raise HTTPException(status_code=403, detail="Forbidden")
    
    body_bytes = await request.body()
    try:
        body = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON")
    
    try:
        req = TokenRequest(**body)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))

    if not req.token:
        raise HTTPException(status_code=422, detail="Token cannot be empty")

    target_caller_id = None
    target_role = None
    target_team_id = None

    specified_count = 0
    if req.team_id is not None:
        specified_count += 1
        target_team_id = req.team_id
        target_role = "team"
        target_caller_id = req.team_id
    if req.role is not None:
        specified_count += 1
        target_role = req.role
        target_caller_id = req.role
    if req.feed is not None:
        specified_count += 1
        if req.feed is True:
            target_role = "feed"
            target_caller_id = "feed"
    if req.scanner is not None:
        specified_count += 1
        if req.scanner is True:
            target_role = "scanner"
            target_caller_id = "scanner"

    if specified_count != 1:
        raise HTTPException(status_code=422, detail="Must specify exactly one role/target")

    with db._db_lock:
        with db.get_connection() as conn:
            cached, status, resp = check_idempotency_and_day(conn, caller["caller_id"], idempotency_key, "/tokens", body_bytes, req.day)
            if cached:
                return JSONResponse(status_code=status, content=resp)

            if target_role == "team":
                t_row = conn.execute("SELECT team_id FROM teams WHERE team_id = ?", (target_team_id,)).fetchone()
                if not t_row:
                    raise HTTPException(status_code=404, detail="Team not found")

            h_row = conn.execute("SELECT token FROM token_history WHERE token = ?", (req.token,)).fetchone()
            if h_row:
                raise HTTPException(status_code=409, detail="token_taken")

            conn.execute("DELETE FROM tokens WHERE caller_id = ?", (target_caller_id,))
            conn.execute(
                "INSERT INTO tokens (token, caller_id, role, team_id) VALUES (?, ?, ?, ?)",
                (req.token, target_caller_id, target_role, target_team_id)
            )
            conn.execute("INSERT INTO token_history (token) VALUES (?)", (req.token,))

            if target_role == "team":
                conn.execute("UPDATE teams SET token = ? WHERE team_id = ?", (req.token, target_team_id))

            if target_role == "team":
                response_data = {"token": {"team_id": target_team_id, "day": req.day}}
            else:
                response_data = {"token": {"day": req.day}}

            update_highest_day_if_success(conn, req.day, 200)
            save_idempotency(conn, caller["caller_id"], idempotency_key, "/tokens", body_bytes, 200, response_data)
            conn.commit()
            return response_data

# -------------------------------------------------------------------------
# Releases (Feed)
# -------------------------------------------------------------------------
class ReleaseRequest(BaseModel):
    package: str
    version: str
    day: int

    @field_validator("package")
    def val_pkg(cls, v):
        return validate_package(v)

    @field_validator("version")
    def val_ver(cls, v):
        return validate_version(v)

    @model_validator(mode="before")
    def val_extra(cls, values):
        if isinstance(values, dict):
            for k in values.keys():
                if k not in {"package", "version", "day"}:
                    raise ValueError(f"Extra field not allowed: {k}")
        return values

@app.post("/releases")
async def post_releases(request: Request, authorization: Optional[str] = Header(None), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    caller = authenticate_caller(authorization)
    if caller["role"] != "feed":
        raise HTTPException(status_code=403, detail="Forbidden")

    body_bytes = await request.body()
    try:
        body = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON")

    try:
        req = ReleaseRequest(**body)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))

    with db._db_lock:
        with db.get_connection() as conn:
            cached, status, resp = check_idempotency_and_day(conn, caller["caller_id"], idempotency_key, "/releases", body_bytes, req.day)
            if cached:
                return JSONResponse(status_code=status, content=resp)

            existing = conn.execute(
                "SELECT package FROM releases WHERE package = ? AND version = ?",
                (req.package, req.version)
            ).fetchone()
            if existing:
                raise HTTPException(status_code=409, detail="already_released")

            conn.execute(
                "INSERT INTO releases (package, version, day) VALUES (?, ?, ?)",
                (req.package, req.version, req.day)
            )

            response_data = {"release": {"package": req.package, "version": req.version, "day": req.day}}
            update_highest_day_if_success(conn, req.day, 201)
            save_idempotency(conn, caller["caller_id"], idempotency_key, "/releases", body_bytes, 201, response_data)
            conn.commit()
            return JSONResponse(status_code=201, content=response_data)

# -------------------------------------------------------------------------
# Advisories (Feed)
# -------------------------------------------------------------------------
class AdvisoryRange(BaseModel):
    introduced: Optional[str] = None
    fixed: Optional[str] = None

    @field_validator("introduced", "fixed")
    def val_ver_opt(cls, v):
        if v is not None:
            return validate_version(v)
        return v

    @model_validator(mode="before")
    def val_extra(cls, values):
        if isinstance(values, dict):
            for k in values.keys():
                if k not in {"introduced", "fixed"}:
                    raise ValueError(f"Extra field not allowed: {k}")
        return values

class AdvisoryRequest(BaseModel):
    advisory_id: str
    package: str
    ranges: List[AdvisoryRange]
    severity: int
    likelihood: int
    day: int

    @field_validator("advisory_id")
    def val_aid(cls, v):
        return validate_id(v)

    @field_validator("package")
    def val_pkg(cls, v):
        return validate_package(v)

    @model_validator(mode="before")
    def val_body(cls, values):
        if isinstance(values, dict):
            allowed = {"advisory_id", "package", "ranges", "severity", "likelihood", "day"}
            for k in values.keys():
                if k not in allowed:
                    raise ValueError(f"Extra field not allowed: {k}")
        return values

@app.post("/advisories")
async def post_advisories(request: Request, authorization: Optional[str] = Header(None), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    caller = authenticate_caller(authorization)
    if caller["role"] != "feed":
        raise HTTPException(status_code=403, detail="Forbidden")

    body_bytes = await request.body()
    try:
        body = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON")

    try:
        req = AdvisoryRequest(**body)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))

    if not (1 <= len(req.ranges) <= 10):
        raise HTTPException(status_code=422, detail="Ranges must be between 1 and 10")
    if not (0 <= req.severity <= 100):
        raise HTTPException(status_code=422, detail="Severity must be 0-100")
    if not (0 <= req.likelihood <= 1000):
        raise HTTPException(status_code=422, detail="Likelihood must be 0-1000")

    with db._db_lock:
        with db.get_connection() as conn:
            cached, status, resp = check_idempotency_and_day(conn, caller["caller_id"], idempotency_key, "/advisories", body_bytes, req.day)
            if cached:
                return JSONResponse(status_code=status, content=resp)

            existing = conn.execute("SELECT advisory_id FROM advisories WHERE advisory_id = ?", (req.advisory_id,)).fetchone()
            if existing:
                raise HTTPException(status_code=409, detail="already_exists")

            ranges_json = json.dumps([r.model_dump() for r in req.ranges])
            conn.execute(
                "INSERT INTO advisories (advisory_id, package, ranges, severity, likelihood, published_day, exploited_day) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (req.advisory_id, req.package, ranges_json, req.severity, req.likelihood, req.day)
            )

            response_data = {
                "advisory": {
                    "advisory_id": req.advisory_id,
                    "package": req.package,
                    "ranges": [r.model_dump() for r in req.ranges],
                    "severity": req.severity,
                    "likelihood": req.likelihood,
                    "published_day": req.day,
                    "exploited_day": None
                }
            }

            update_highest_day_if_success(conn, req.day, 201)
            save_idempotency(conn, caller["caller_id"], idempotency_key, "/advisories", body_bytes, 201, response_data)
            conn.commit()
            return JSONResponse(status_code=201, content=response_data)

class ExploitRequest(BaseModel):
    day: int

    @model_validator(mode="before")
    def val_extra(cls, values):
        if isinstance(values, dict):
            for k in values.keys():
                if k not in {"day"}:
                    raise ValueError(f"Extra field not allowed: {k}")
        return values

@app.post("/advisories/{advisory_id}/exploited")
async def post_advisory_exploited(advisory_id: str, request: Request, authorization: Optional[str] = Header(None), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    validate_id(advisory_id)
    caller = authenticate_caller(authorization)
    if caller["role"] != "feed":
        raise HTTPException(status_code=403, detail="Forbidden")

    body_bytes = await request.body()
    try:
        body = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON")

    try:
        req = ExploitRequest(**body)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))

    with db._db_lock:
        with db.get_connection() as conn:
            cached, status, resp = check_idempotency_and_day(conn, caller["caller_id"], idempotency_key, f"/advisories/{advisory_id}/exploited", body_bytes, req.day)
            if cached:
                return JSONResponse(status_code=status, content=resp)

            adv = conn.execute("SELECT * FROM advisories WHERE advisory_id = ?", (advisory_id,)).fetchone()
            if not adv:
                raise HTTPException(status_code=404, detail="Advisory not found")
            if adv["exploited_day"] is not None:
                raise HTTPException(status_code=409, detail="already_exploited")

            conn.execute("UPDATE advisories SET exploited_day = ? WHERE advisory_id = ?", (req.day, advisory_id))

            updated_adv = {
                "advisory_id": adv["advisory_id"],
                "package": adv["package"],
                "ranges": json.loads(adv["ranges"]),
                "severity": adv["severity"],
                "likelihood": adv["likelihood"],
                "published_day": adv["published_day"],
                "exploited_day": req.day
            }
            response_data = {"advisory": updated_adv}

            update_highest_day_if_success(conn, req.day, 200)
            save_idempotency(conn, caller["caller_id"], idempotency_key, f"/advisories/{advisory_id}/exploited", body_bytes, 200, response_data)
            conn.commit()
            return response_data

@app.get("/advisories/{advisory_id}")
def get_advisory(advisory_id: str, authorization: Optional[str] = Header(None)):
    validate_id(advisory_id)
    caller = authenticate_caller(authorization)
    if caller["role"] != "ops":
        raise HTTPException(status_code=403, detail="Forbidden")

    with db.get_connection() as conn:
        adv = conn.execute("SELECT * FROM advisories WHERE advisory_id = ?", (advisory_id,)).fetchone()
        if not adv:
            raise HTTPException(status_code=404, detail="Advisory not found")
        
        return {
            "advisory": {
                "advisory_id": adv["advisory_id"],
                "package": adv["package"],
                "ranges": json.loads(adv["ranges"]),
                "severity": adv["severity"],
                "likelihood": adv["likelihood"],
                "published_day": adv["published_day"],
                "exploited_day": adv["exploited_day"]
            }
        }

# -------------------------------------------------------------------------
# Deployments & Scans (Scanner, Team, Ops)
# -------------------------------------------------------------------------
class ScanPackage(BaseModel):
    package: str
    version: str

    @field_validator("package")
    def val_pkg(cls, v):
        return validate_package(v)

    @field_validator("version")
    def val_ver(cls, v):
        return validate_version(v)

    @model_validator(mode="before")
    def val_extra(cls, values):
        if isinstance(values, dict):
            for k in values.keys():
                if k not in {"package", "version"}:
                    raise ValueError(f"Extra field not allowed: {k}")
        return values

class ScanRequest(BaseModel):
    day: int
    packages: List[ScanPackage]

    @model_validator(mode="before")
    def val_extra(cls, values):
        if isinstance(values, dict):
            for k in values.keys():
                if k not in {"day", "packages"}:
                    raise ValueError(f"Extra field not allowed: {k}")
        return values

@app.post("/deployments/{deployment_id}/scans")
async def post_scan(deployment_id: str, request: Request, authorization: Optional[str] = Header(None), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    validate_id(deployment_id)
    caller = authenticate_caller(authorization)
    if caller["role"] != "scanner":
        raise HTTPException(status_code=403, detail="Forbidden")

    body_bytes = await request.body()
    try:
        body = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON")

    try:
        req = ScanRequest(**body)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))

    seen_pkgs = set()
    for p in req.packages:
        if p.package in seen_pkgs:
            raise HTTPException(status_code=422, detail="Duplicate package in scan")
        seen_pkgs.add(p.package)

    with db._db_lock:
        with db.get_connection() as conn:
            cached, status, resp = check_idempotency_and_day(conn, caller["caller_id"], idempotency_key, f"/deployments/{deployment_id}/scans", body_bytes, req.day)
            if cached:
                return JSONResponse(status_code=status, content=resp)

            dep = conn.execute("SELECT * FROM deployments WHERE deployment_id = ?", (deployment_id,)).fetchone()
            if not dep:
                raise HTTPException(status_code=404, detail="Deployment not found")

            for p in req.packages:
                rel = conn.execute(
                    "SELECT package FROM releases WHERE package = ? AND version = ?",
                    (p.package, p.version)
                ).fetchone()
                if not rel:
                    raise HTTPException(status_code=409, detail="unknown_release")

            pkgs_json = json.dumps([p.model_dump() for p in req.packages])
            conn.execute(
                "INSERT OR REPLACE INTO scans (deployment_id, day, packages) VALUES (?, ?, ?)",
                (deployment_id, req.day, pkgs_json)
            )
            conn.execute(
                "UPDATE deployments SET last_scan_day = ? WHERE deployment_id = ?",
                (req.day, deployment_id)
            )

            crit, windows = get_deployment_criticality_windows_at_day(conn, deployment_id, req.day)
            response_data = {
                "deployment": {
                    "deployment_id": dep["deployment_id"],
                    "team_id": dep["team_id"],
                    "criticality": crit,
                    "windows": windows,
                    "packages": sorted([p.model_dump() for p in req.packages], key=lambda x: x["package"]),
                    "last_scan_day": req.day
                }
            }

            update_highest_day_if_success(conn, req.day, 200)
            save_idempotency(conn, caller["caller_id"], idempotency_key, f"/deployments/{deployment_id}/scans", body_bytes, 200, response_data)
            conn.commit()
            return response_data

@app.get("/deployments/{deployment_id}")
def get_deployment(deployment_id: str, authorization: Optional[str] = Header(None)):
    validate_id(deployment_id)
    caller = authenticate_caller(authorization)

    with db.get_connection() as conn:
        dep = conn.execute("SELECT * FROM deployments WHERE deployment_id = ?", (deployment_id,)).fetchone()
        if not dep:
            raise HTTPException(status_code=404, detail="Deployment not found")

        if caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
            raise HTTPException(status_code=404, detail="Deployment not found")
        elif caller["role"] not in ("team", "ops"):
            raise HTTPException(status_code=403, detail="Forbidden")

        highest_day = db.get_highest_accepted_day(conn)
        pkgs = get_deployment_packages_at_day(conn, deployment_id, highest_day)
        crit, windows = get_deployment_criticality_windows_at_day(conn, deployment_id, highest_day)

        return {
            "deployment": {
                "deployment_id": dep["deployment_id"],
                "team_id": dep["team_id"],
                "criticality": crit,
                "windows": windows,
                "packages": sorted(pkgs, key=lambda x: x["package"]),
                "last_scan_day": dep["last_scan_day"]
            }
        }

class ChangeRequest(BaseModel):
    day: int
    criticality: Optional[int] = None
    windows: Optional[List[int]] = None

    @model_validator(mode="before")
    def val_body(cls, values):
        if isinstance(values, dict):
            allowed = {"day", "criticality", "windows"}
            for k in values.keys():
                if k not in allowed:
                    raise ValueError(f"Extra field not allowed: {k}")
            if values.get("criticality") is None and values.get("windows") is None:
                raise ValueError("Must specify at least criticality or windows")
        return values

@app.post("/deployments/{deployment_id}/changes")
async def post_deployment_change(deployment_id: str, request: Request, authorization: Optional[str] = Header(None), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    validate_id(deployment_id)
    caller = authenticate_caller(authorization)
    if caller["role"] != "ops":
        raise HTTPException(status_code=403, detail="Forbidden")

    body_bytes = await request.body()
    try:
        body = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON")

    try:
        req = ChangeRequest(**body)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))

    if req.criticality is not None and not (1 <= req.criticality <= 5):
        raise HTTPException(status_code=422, detail="Criticality out of range")
    if req.windows is not None:
        if not isinstance(req.windows, list) or len(req.windows) == 0:
            raise HTTPException(status_code=422, detail="Windows must be non-empty list")
        for w in req.windows:
            if not isinstance(w, int) or not (0 <= w <= 6):
                raise HTTPException(status_code=422, detail="Window invalid")
        if len(set(req.windows)) != len(req.windows):
            raise HTTPException(status_code=422, detail="Windows must be distinct")

    with db._db_lock:
        with db.get_connection() as conn:
            cached, status, resp = check_idempotency_and_day(conn, caller["caller_id"], idempotency_key, f"/deployments/{deployment_id}/changes", body_bytes, req.day)
            if cached:
                return JSONResponse(status_code=status, content=resp)

            dep = conn.execute("SELECT * FROM deployments WHERE deployment_id = ?", (deployment_id,)).fetchone()
            if not dep:
                raise HTTPException(status_code=404, detail="Deployment not found")

            curr_crit, curr_windows = get_deployment_criticality_windows_at_day(conn, deployment_id, req.day - 1 if req.day > 0 else 0)
            new_crit = req.criticality if req.criticality is not None else curr_crit
            new_windows = req.windows if req.windows is not None else curr_windows

            conn.execute(
                "INSERT OR REPLACE INTO deployment_changes (deployment_id, day, criticality, windows) VALUES (?, ?, ?, ?)",
                (deployment_id, req.day, new_crit, json.dumps(new_windows))
            )

            pkgs = get_deployment_packages_at_day(conn, deployment_id, req.day)
            response_data = {
                "deployment": {
                    "deployment_id": dep["deployment_id"],
                    "team_id": dep["team_id"],
                    "criticality": new_crit,
                    "windows": new_windows,
                    "packages": sorted(pkgs, key=lambda x: x["package"]),
                    "last_scan_day": dep["last_scan_day"]
                }
            }

            update_highest_day_if_success(conn, req.day, 200)
            save_idempotency(conn, caller["caller_id"], idempotency_key, f"/deployments/{deployment_id}/changes", body_bytes, 200, response_data)
            conn.commit()
            return response_data

# -------------------------------------------------------------------------
# Exposures Endpoint
# -------------------------------------------------------------------------
@app.get("/exposures")
def get_exposures(
    deployment_id: Optional[str] = Query(None),
    limit: int = Query(100),
    after: Optional[str] = Query(None),
    authorization: Optional[str] = Header(None)
):
    caller = authenticate_caller(authorization)
    if not (1 <= limit <= 500):
        raise HTTPException(status_code=422, detail="Limit must be between 1 and 500")

    after_dep = None
    after_adv = None
    if after is not None:
        parts = after.split("/")
        if len(parts) != 2:
            raise HTTPException(status_code=422, detail="Invalid after format")
        after_dep, after_adv = parts

    with db.get_connection() as conn:
        highest_day = db.get_highest_accepted_day(conn)

        if deployment_id is not None:
            validate_id(deployment_id)
            dep = conn.execute("SELECT team_id FROM deployments WHERE deployment_id = ?", (deployment_id,)).fetchone()
            if not dep:
                raise HTTPException(status_code=404, detail="Deployment not found")
            if caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
                raise HTTPException(status_code=404, detail="Deployment not found")
        elif caller["role"] == "team":
            pass
        elif caller["role"] != "ops":
            raise HTTPException(status_code=403, detail="Forbidden")

        exposures_list = []
        
        dep_query = "SELECT * FROM deployments"
        dep_params = []
        if deployment_id is not None:
            dep_query += " WHERE deployment_id = ?"
            dep_params.append(deployment_id)
        elif caller["role"] == "team":
            dep_query += " WHERE team_id = ?"
            dep_params.append(caller["team_id"])

        deployments = conn.execute(dep_query, dep_params).fetchall()
        advisories = conn.execute("SELECT * FROM advisories").fetchall()

        for d in deployments:
            d_id = d["deployment_id"]
            
            # To compute accurate exposure history and preserve original opened_day per continuous exposure period,
            # we inspect all scans and advisories up to highest_day.
            # Let's trace day by day or find exact first day of exposure.
            # Actually, we can check existing exposures in the exposures table, or compute dynamically:
            # An exposure opens on the first day rule 2 starts to hold.
            # Let's check if there is already a stored exposure or compute opening day by scanning history from day 0 to highest_day.
            
            # Let's collect all days where scans occurred or advisories published up to highest_day
            scan_rows = conn.execute("SELECT day, packages FROM scans WHERE deployment_id = ? AND day <= ? ORDER BY day ASC", (d_id, highest_day)).fetchall()
            if not scan_rows:
                continue

            for adv in advisories:
                a_id = adv["advisory_id"]
                pkg = adv["package"]
                ranges = json.loads(adv["ranges"])
                pub_day = adv["published_day"]

                # Find when this deployment was running an affected version in range
                # We can check day by day or find the exact earliest day >= pub_day where the scan covered it.
                # Since days are discrete integers up to highest_day (max ~180), we can check each day or find transitions.
                
                first_exposed_day = None
                current_version = None

                for day in range(0, highest_day + 1):
                    pkgs = get_deployment_packages_at_day(conn, d_id, day)
                    pkg_map = {p["package"]: p["version"] for p in pkgs}
                    
                    if pkg in pkg_map and day >= pub_day:
                        v = pkg_map[pkg]
                        in_range = any(version_in_range(v, r.get("introduced"), r.get("fixed")) for r in ranges)
                        if in_range:
                            if first_exposed_day is None:
                                first_exposed_day = day
                                current_version = v
                        else:
                            if first_exposed_day is not None:
                                # Check if currently exposed at highest_day (if first_exposed_day opened and didn't close before highest_day)
                                pass
                            first_exposed_day = None
                            current_version = None
                    else:
                        first_exposed_day = None
                        current_version = None

                # More robust: let's find if currently exposed at highest_day
                pkgs_latest = get_deployment_packages_at_day(conn, d_id, highest_day)
                pkg_map_latest = {p["package"]: p["version"] for p in pkgs_latest}
                if pkg not in pkg_map_latest:
                    continue
                v_latest = pkg_map_latest[pkg]
                if not any(version_in_range(v_latest, r.get("introduced"), r.get("fixed")) for r in ranges):
                    continue
                if highest_day < pub_day:
                    continue

                # Find the exact opening day of this current exposure span (working backwards from highest_day)
                opened_day = pub_day
                for day in range(highest_day, pub_day - 1, -1):
                    pkgs_d = get_deployment_packages_at_day(conn, d_id, day)
                    pm_d = {p["package"]: p["version"] for p in pkgs_d}
                    if pkg not in pm_d or not any(version_in_range(pm_d[pkg], r.get("introduced"), r.get("fixed")) for r in ranges):
                        opened_day = day + 1
                        break
                
                # Also ensure opened_day is at least the scan day that introduced it and pub_day
                scan_row = conn.execute(
                    "SELECT day FROM scans WHERE deployment_id = ? AND day <= ? ORDER BY day DESC LIMIT 1",
                    (d_id, highest_day)
                ).fetchone()
                scan_day = scan_row["day"] if scan_row else 0
                opened_day = max(pub_day, scan_day, opened_day)

                # Check stored exposure in DB to preserve exact opened_day if previously recorded!
                stored_exp = conn.execute(
                    "SELECT opened_day FROM exposures WHERE deployment_id = ? AND advisory_id = ? AND closed_day IS NULL",
                    (d_id, a_id)
                ).fetchone()
                if stored_exp:
                    opened_day = stored_exp["opened_day"]
                else:
                    # Check if there is any stored exposure for this deployment and advisory
                    stored_any = conn.execute(
                        "SELECT opened_day FROM exposures WHERE deployment_id = ? AND advisory_id = ? ORDER BY opened_day DESC LIMIT 1",
                        (d_id, a_id)
                    ).fetchone()
                    if stored_any and highest_day >= stored_any["opened_day"]:
                        opened_day = stored_any["opened_day"]
                    else:
                        # Record in exposures table if not present
                        fix_by_val = compute_fix_by(opened_day, adv["severity"])
                        exploited_val = 1 if (adv["exploited_day"] is not None and adv["exploited_day"] <= opened_day) else 0
                        conn.execute(
                            "INSERT OR IGNORE INTO exposures (deployment_id, advisory_id, package, version, opened_day, closed_day, fix_by, exploited) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
                            (d_id, a_id, pkg, v_latest, opened_day, fix_by_val, exploited_val)
                        )
                        conn.commit()

                fix_by = compute_fix_by(opened_day, adv["severity"])
                exploited = (adv["exploited_day"] is not None and adv["exploited_day"] <= highest_day)
                overdue = highest_day > fix_by

                exposures_list.append({
                    "deployment_id": d_id,
                    "advisory_id": a_id,
                    "package": pkg,
                    "version": v_latest,
                    "opened_day": opened_day,
                    "fix_by": fix_by,
                    "exploited": exploited,
                    "overdue": overdue
                })

        exposures_list.sort(key=lambda x: (x["deployment_id"], x["advisory_id"]))

        if after_dep is not None and after_adv is not None:
            exposures_list = [e for e in exposures_list if (e["deployment_id"], e["advisory_id"]) > (after_dep, after_adv)]

        has_more = len(exposures_list) > limit
        if has_more:
            exposures_list = exposures_list[:limit]

        return {
            "exposures": exposures_list,
            "has_more": has_more
        }

# -------------------------------------------------------------------------
# Plans Endpoint (Ops)
# -------------------------------------------------------------------------
class PlanRequest(BaseModel):
    day: int
    slots: int

    @model_validator(mode="before")
    def val_body(cls, values):
        if isinstance(values, dict):
            allowed = {"day", "slots"}
            for k in values.keys():
                if k not in allowed:
                    raise ValueError(f"Extra field not allowed: {k}")
        return values

@app.post("/plans")
async def post_plans(request: Request, authorization: Optional[str] = Header(None), idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    caller = authenticate_caller(authorization)
    if caller["role"] != "ops":
        raise HTTPException(status_code=403, detail="Forbidden")

    body_bytes = await request.body()
    try:
        body = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON")

    try:
        req = PlanRequest(**body)
    except Exception as e:
        raise HTTPException(status_code=422, detail=str(e))

    if not (0 <= req.slots <= 1000):
        raise HTTPException(status_code=422, detail="Slots must be between 0 and 1000")

    with db._db_lock:
        with db.get_connection() as conn:
            cached, status, resp = check_idempotency_and_day(conn, caller["caller_id"], idempotency_key, "/plans", body_bytes, req.day)
            if cached:
                return JSONResponse(status_code=status, content=resp)

            existing_plan = conn.execute("SELECT day FROM plans WHERE day = ?", (req.day,)).fetchone()
            if existing_plan:
                raise HTTPException(status_code=409, detail="already_planned")

            day = req.day
            slots_left = req.slots
            upgrades = []
            
            deployments = conn.execute("SELECT * FROM deployments").fetchall()
            advisories = conn.execute("SELECT * FROM advisories").fetchall()
            releases = conn.execute("SELECT package, version, day FROM releases").fetchall()
            
            released_pkgs = {}
            for r in releases:
                released_pkgs.setdefault(r["package"], []).append(r["version"])
            for pkg in released_pkgs:
                released_pkgs[pkg].sort(key=parse_version)

            candidate_exposures = []
            for d in deployments:
                d_id = d["deployment_id"]
                crit, windows = get_deployment_criticality_windows_at_day(conn, d_id, day)
                if (day % 7) not in windows:
                    continue
                
                pkgs = get_deployment_packages_at_day(conn, d_id, day)
                pkg_map = {p["package"]: p["version"] for p in pkgs}

                for adv in advisories:
                    a_id = adv["advisory_id"]
                    pkg = adv["package"]
                    if pkg not in pkg_map:
                        continue
                    v = pkg_map[pkg]
                    ranges = json.loads(adv["ranges"])
                    if not any(version_in_range(v, r.get("introduced"), r.get("fixed")) for r in ranges):
                        continue

                    scan_row = conn.execute(
                        "SELECT day FROM scans WHERE deployment_id = ? AND day <= ? ORDER BY day DESC LIMIT 1",
                        (d_id, day)
                    ).fetchone()
                    opened_day = max(adv["published_day"], scan_row["day"] if scan_row else 0)
                    fix_by = compute_fix_by(opened_day, adv["severity"])
                    exploited_mult = 10 if (adv["exploited_day"] is not None and adv["exploited_day"] <= day) else 1
                    overdue_mult = 5 if day > fix_by else 1
                    weight = crit * adv["severity"] * exploited_mult * overdue_mult

                    valid_upgrades = []
                    for rv in released_pkgs.get(pkg, []):
                        if compare_versions(rv, v) > 0:
                            if not any(version_in_range(rv, r.get("introduced"), r.get("fixed")) for r in ranges):
                                valid_upgrades.append(rv)

                    if valid_upgrades:
                        oldest_newer = valid_upgrades[0]
                        candidate_exposures.append({
                            "deployment_id": d_id,
                            "package": pkg,
                            "current_version": v,
                            "target_version": oldest_newer,
                            "advisory_id": a_id,
                            "weight": weight
                        })

            candidate_exposures.sort(key=lambda x: (-x["weight"], x["deployment_id"], x["advisory_id"]))

            upgraded_pairs = set()
            for cand in candidate_exposures:
                if slots_left <= 0:
                    break
                pair = (cand["deployment_id"], cand["package"])
                if pair in upgraded_pairs:
                    continue
                upgraded_pairs.add(pair)
                upgrades.append({
                    "deployment_id": cand["deployment_id"],
                    "package": cand["package"],
                    "version": cand["target_version"]
                })
                slots_left -= 1

            upgrades.sort(key=lambda x: (x["deployment_id"], x["package"]))
            upgrades_json = json.dumps(upgrades)

            conn.execute(
                "INSERT INTO plans (day, slots, upgrades) VALUES (?, ?, ?)",
                (req.day, req.slots, upgrades_json)
            )

            response_data = {
                "plan": {
                    "day": req.day,
                    "slots": req.slots,
                    "upgrades": upgrades
                }
            }

            update_highest_day_if_success(conn, req.day, 201)
            save_idempotency(conn, caller["caller_id"], idempotency_key, "/plans", body_bytes, 201, response_data)
            conn.commit()
            return JSONResponse(status_code=201, content=response_data)

# -------------------------------------------------------------------------
# Summary Endpoint (Ops)
# -------------------------------------------------------------------------
@app.get("/summary")
def get_summary(authorization: Optional[str] = Header(None)):
    caller = authenticate_caller(authorization)
    if caller["role"] != "ops":
        raise HTTPException(status_code=403, detail="Forbidden")

    with db.get_connection() as conn:
        highest_day = db.get_highest_accepted_day(conn)
        
        deployments = conn.execute("SELECT * FROM deployments").fetchall()
        advisories = conn.execute("SELECT * FROM advisories").fetchall()

        open_exposures_count = 0
        overdue_count = 0
        exploited_open_count = 0
        total_risk = 0

        for d in deployments:
            d_id = d["deployment_id"]
            pkgs = get_deployment_packages_at_day(conn, d_id, highest_day)
            pkg_map = {p["package"]: p["version"] for p in pkgs}
            crit, windows = get_deployment_criticality_windows_at_day(conn, d_id, highest_day)

            for adv in advisories:
                pkg = adv["package"]
                if pkg not in pkg_map:
                    continue
                v = pkg_map[pkg]
                ranges = json.loads(adv["ranges"])
                if not any(version_in_range(v, r.get("introduced"), r.get("fixed")) for r in ranges):
                    continue

                scan_row = conn.execute(
                    "SELECT day FROM scans WHERE deployment_id = ? AND day <= ? ORDER BY day DESC LIMIT 1",
                    (d_id, highest_day)
                ).fetchone()
                pub_day = adv["published_day"]
                scan_day = scan_row["day"] if scan_row else 0
                
                # Preserve opened_day if recorded in exposures table
                stored_exp = conn.execute(
                    "SELECT opened_day FROM exposures WHERE deployment_id = ? AND advisory_id = ? AND closed_day IS NULL",
                    (d_id, adv["advisory_id"])
                ).fetchone()
                if stored_exp:
                    opened_day = stored_exp["opened_day"]
                else:
                    opened_day = max(pub_day, scan_day)

                fix_by = compute_fix_by(opened_day, adv["severity"])
                exploited = (adv["exploited_day"] is not None and adv["exploited_day"] <= highest_day)
                overdue = highest_day > fix_by

                open_exposures_count += 1
                if overdue:
                    overdue_count += 1
                if exploited:
                    exploited_open_count += 1

                exploited_mult = 10 if exploited else 1
                overdue_mult = 5 if overdue else 1
                weight = crit * adv["severity"] * exploited_mult * overdue_mult
                total_risk += weight

        return {
            "day": highest_day,
            "open_exposures": open_exposures_count,
            "overdue": overdue_count,
            "exploited_open": exploited_open_count,
            "risk": total_risk
        }
