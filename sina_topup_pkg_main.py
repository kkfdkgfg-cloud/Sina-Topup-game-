import os
import json
import time
import uuid
import sqlite3
import hashlib
import secrets
from typing import Any, Dict, List, Optional
from contextlib import contextmanager

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:
    psycopg2 = None
    RealDictCursor = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
KHMER_TOPUP_BASE = "https://khmer-topup.com/api/v1"
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]

USE_POSTGRES = bool(DATABASE_URL and psycopg2 is not None)
SQLITE_PATH = os.getenv("SQLITE_PATH", os.path.join(BASE_DIR, "sina_topup.db"))

DEFAULT_ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123").strip() or "admin123"
DEFAULT_API_KEY = os.getenv("KHMER_TOPUP_API_KEY", "").strip()

app = FastAPI(title="SINA TOPUP — Persistent Fullstack Store")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# Persistent Database Layer (PostgreSQL + SQLite Fallback)
# ============================================================

def _adapt_sql(query: str) -> str:
    if USE_POSTGRES:
        return query.replace("?", "%s")
    return query


@contextmanager
def get_db():
    if USE_POSTGRES:
        conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(SQLITE_PATH, timeout=20)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def db_fetchall(conn, query: str, params: tuple = ()) -> List[Dict[str, Any]]:
    cur = conn.cursor()
    cur.execute(_adapt_sql(query), params)
    rows = cur.fetchall()
    cur.close()
    return [dict(r) for r in rows]


def db_fetchone(conn, query: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
    cur = conn.cursor()
    cur.execute(_adapt_sql(query), params)
    row = cur.fetchone()
    cur.close()
    return dict(row) if row else None


def db_execute(conn, query: str, params: tuple = ()) -> None:
    cur = conn.cursor()
    cur.execute(_adapt_sql(query), params)
    cur.close()


def hash_password(pw: str) -> str:
    return hashlib.sha256(f"sina_topup_salt::{pw}".encode("utf-8")).hexdigest()


def init_db():
    with get_db() as conn:
        db_execute(conn, """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        db_execute(conn, """
            CREATE TABLE IF NOT EXISTS games (
                slug TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                custom_name TEXT DEFAULT '',
                image TEXT DEFAULT '',
                category TEXT DEFAULT 'Mobile',
                id_label TEXT DEFAULT 'Player ID',
                server_label TEXT DEFAULT '',
                packages_json TEXT NOT NULL DEFAULT '[]',
                sort_order INTEGER DEFAULT 0,
                active INTEGER DEFAULT 1,
                updated_at REAL DEFAULT 0
            )
        """)
        db_execute(conn, """
            CREATE TABLE IF NOT EXISTS orders (
                order_code TEXT PRIMARY KEY,
                reference TEXT DEFAULT '',
                game_slug TEXT DEFAULT '',
                game_name TEXT DEFAULT '',
                package_id INTEGER DEFAULT 0,
                package_name TEXT DEFAULT '',
                player_id TEXT DEFAULT '',
                server_id TEXT DEFAULT '',
                nickname TEXT DEFAULT '',
                cost_price REAL DEFAULT 0,
                sell_price REAL DEFAULT 0,
                status TEXT DEFAULT 'processing',
                created_at REAL DEFAULT 0
            )
        """)
        db_execute(conn, """
            CREATE TABLE IF NOT EXISTS admin_sessions (
                token TEXT PRIMARY KEY,
                created_at REAL NOT NULL
            )
        """)

        defaults = {
            "api_key": DEFAULT_API_KEY,
            "profit_type": "fixed",
            "profit_value": "0.10",
            "admin_password_hash": hash_password(DEFAULT_ADMIN_PASSWORD),
        }
        for k, v in defaults.items():
            existing = db_fetchone(conn, "SELECT key FROM settings WHERE key = ?", (k,))
            if not existing:
                db_execute(conn, "INSERT INTO settings (key, value) VALUES (?, ?)", (k, v))
            elif k == "api_key" and not (db_fetchone(conn, "SELECT value FROM settings WHERE key = ?", (k,)) or {}).get("value") and DEFAULT_API_KEY:
                db_execute(conn, "UPDATE settings SET value = ? WHERE key = ?", (DEFAULT_API_KEY, k))


init_db()


def get_setting(key: str, default: str = "") -> str:
    with get_db() as conn:
        row = db_fetchone(conn, "SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with get_db() as conn:
        existing = db_fetchone(conn, "SELECT key FROM settings WHERE key = ?", (key,))
        if existing:
            db_execute(conn, "UPDATE settings SET value = ? WHERE key = ?", (str(value), key))
        else:
            db_execute(conn, "INSERT INTO settings (key, value) VALUES (?, ?)", (key, str(value)))


def calc_sell_price(cost: float, profit_type: str, profit_value: float) -> float:
    try:
        c = float(cost or 0)
        p = float(profit_value or 0)
    except (ValueError, TypeError):
        return 0.0
    if profit_type == "percent":
        sell = c + (c * p / 100.0)
    else:
        sell = c + p
    return round(max(sell, 0.0), 2)


def verify_admin(x_admin_token: Optional[str]) -> None:
    if not x_admin_token:
        raise HTTPException(status_code=401, detail="សូមចូលគណនី Admin ជាមុនសិន")
    with get_db() as conn:
        row = db_fetchone(conn, "SELECT token FROM admin_sessions WHERE token = ?", (x_admin_token,))
        if not row:
            raise HTTPException(status_code=401, detail="សម័យប្រើប្រាស់ Admin ផុតកំណត់ សូមចូលម្តងទៀត")


async def call_khmer_topup(
    method: str,
    path: str,
    api_key: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    key = (api_key if api_key is not None else get_setting("api_key", "")).strip()
    if not key:
        raise HTTPException(status_code=400, detail="មិនទាន់បានភ្ជាប់ Khmer TopUp API Key នៅក្នុង Admin Panel ទេ")

    url = f"{KHMER_TOPUP_BASE}/{path.lstrip('/')}"
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {key}",
        "X-API-Key": key,
    }
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.request(
                method=method,
                url=url,
                headers=headers,
                params=params,
                json=json_body,
            )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="ការតភ្ជាប់ទៅ khmer-topup.com យូរពេក (Timeout)")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"មិនអាចភ្ជាប់ទៅ khmer-topup.com បានទេ: {str(e)}")

    try:
        data = resp.json()
    except Exception:
        data = {"raw": resp.text}

    if resp.status_code == 401 or resp.status_code == 403:
        raise HTTPException(status_code=401, detail="API Key មិនត្រឹមត្រូវ ឬគ្មានសិទ្ធិប្រើប្រាស់ (401)")
    if resp.status_code == 429:
        raise HTTPException(status_code=429, detail="ហៅ API ញឹកញាប់ពេក (Rate limit) សូមរង់ចាំបន្តិច")
    if resp.status_code >= 400:
        msg = data.get("message") or data.get("error") or f"API Error HTTP {resp.status_code}"
        raise HTTPException(status_code=resp.status_code, detail=str(msg))

    return data


def format_game_row(row: Dict[str, Any], profit_type: str, profit_value: float, include_cost: bool = False) -> Dict[str, Any]:
    try:
        raw_pkgs = json.loads(row.get("packages_json") or "[]")
    except Exception:
        raw_pkgs = []

    packages = []
    for p in raw_pkgs:
        cost = float(p.get("price") or 0)
        sell = calc_sell_price(cost, profit_type, profit_value)
        pkg_obj = {
            "package_id": p.get("package_id"),
            "name": p.get("name", ""),
            "price": sell,
            "tag": p.get("tag"),
        }
        if include_cost:
            pkg_obj["cost_price"] = round(cost, 4)
        packages.append(pkg_obj)

    display_name = (row.get("custom_name") or "").strip() or row.get("name", "")
    return {
        "slug": row["slug"],
        "name": display_name,
        "original_name": row.get("name", ""),
        "custom_name": row.get("custom_name") or "",
        "image": row.get("image") or "",
        "category": row.get("category") or "Mobile",
        "id_label": row.get("id_label") or "Player ID",
        "server_label": row.get("server_label") or "",
        "active": bool(row.get("active", 1)),
        "packages": packages,
        "updated_at": row.get("updated_at") or 0,
    }


def upsert_game_record(conn, g: Dict[str, Any]) -> None:
    slug = str(g.get("slug") or "").strip()
    if not slug:
        return
    name = str(g.get("name") or slug).strip()
    image = str(g.get("image") or "").strip() if g.get("image") else ""
    category = str(g.get("category") or "Mobile").strip() if g.get("category") else "Mobile"
    id_label = str(g.get("id_label") or "Player ID").strip() if g.get("id_label") else "Player ID"
    server_label = str(g.get("server_label") or "").strip() if g.get("server_label") else ""
    pkgs_json = json.dumps(g.get("packages") or [], ensure_ascii=False)
    now = time.time()

    existing = db_fetchone(conn, "SELECT slug, custom_name, sort_order FROM games WHERE slug = ?", (slug,))
    if existing:
        db_execute(
            conn,
            """
            UPDATE games
            SET name = ?, image = ?, category = ?, id_label = ?, server_label = ?,
                packages_json = ?, active = 1, updated_at = ?
            WHERE slug = ?
            """,
            (name, image, category, id_label, server_label, pkgs_json, now, slug),
        )
    else:
        count_row = db_fetchone(conn, "SELECT COUNT(*) AS cnt FROM games")
        sort_order = int((count_row or {}).get("cnt") or 0)
        db_execute(
            conn,
            """
            INSERT INTO games (slug, name, custom_name, image, category, id_label, server_label, packages_json, sort_order, active, updated_at)
            VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (slug, name, image, category, id_label, server_label, pkgs_json, sort_order, now),
        )


# ============================================================
# Pydantic Models
# ============================================================

class LoginReq(BaseModel):
    password: str


class ConfigUpdateReq(BaseModel):
    api_key: Optional[str] = None
    profit_type: Optional[str] = None
    profit_value: Optional[float] = None
    new_password: Optional[str] = None


class ImportOneReq(BaseModel):
    slug: str
    game: Optional[Dict[str, Any]] = None


class GameEditReq(BaseModel):
    custom_name: Optional[str] = None
    active: Optional[bool] = None


class PlaceOrderReq(BaseModel):
    game_slug: str
    package_id: int
    player_id: str
    server_id: Optional[str] = ""
    nickname: Optional[str] = ""


class RestoreBackupReq(BaseModel):
    settings: Optional[Dict[str, Any]] = None
    games: Optional[List[Dict[str, Any]]] = None
    orders: Optional[List[Dict[str, Any]]] = None


# ============================================================
# Frontend Entrypoint
# ============================================================

@app.get("/")
async def serve_home():
    for fname in ("index.html", "sina_topup.html"):
        fpath = os.path.join(BASE_DIR, fname)
        if os.path.exists(fpath):
            return FileResponse(fpath)
    return JSONResponse({"status": "ok", "message": "SINA TOPUP Server is running"})


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "database": "PostgreSQL" if USE_POSTGRES else "SQLite",
        "persistent": USE_POSTGRES,
    }


# ============================================================
# Public Storefront Endpoints (API Key stays hidden on Server)
# ============================================================

@app.get("/api/store/games")
async def public_store_games():
    profit_type = get_setting("profit_type", "fixed")
    profit_value = float(get_setting("profit_value", "0.10") or 0)
    with get_db() as conn:
        rows = db_fetchall(conn, "SELECT * FROM games WHERE active = 1 ORDER BY sort_order ASC, name ASC")
    games = [format_game_row(r, profit_type, profit_value, include_cost=False) for r in rows]
    return {"games": games, "count": len(games)}


@app.get("/api/store/check")
async def public_check_account(slug: str, player_id: str, server_id: str = ""):
    params: Dict[str, Any] = {"slug": slug.strip(), "player_id": player_id.strip()}
    if server_id and server_id.strip():
        params["server_id"] = server_id.strip()
    data = await call_khmer_topup("GET", "/check", params=params)
    return data


@app.post("/api/store/order")
async def public_place_order(req: PlaceOrderReq):
    player_id = req.player_id.strip()
    server_id = (req.server_id or "").strip()
    if not player_id:
        raise HTTPException(status_code=400, detail="សូមបញ្ចូល Player ID")

    profit_type = get_setting("profit_type", "fixed")
    profit_value = float(get_setting("profit_value", "0.10") or 0)

    with get_db() as conn:
        game_row = db_fetchone(conn, "SELECT * FROM games WHERE slug = ?", (req.game_slug,))
    if not game_row:
        raise HTTPException(status_code=404, detail="រកមិនឃើញហ្គេមនេះក្នុងហាងទេ")

    formatted = format_game_row(game_row, profit_type, profit_value, include_cost=True)
    pkg = next((p for p in formatted["packages"] if int(p["package_id"]) == int(req.package_id)), None)
    if not pkg:
        raise HTTPException(status_code=404, detail="រកមិនឃើញកញ្ចប់ពេជ្រនេះទេ")

    ref = f"SINA-{int(time.time())}-{uuid.uuid4().hex[:6].upper()}"
    payload: Dict[str, Any] = {
        "package_id": int(req.package_id),
        "player_id": player_id,
        "reference": ref,
    }
    if server_id:
        payload["server_id"] = server_id

    api_res = await call_khmer_topup("POST", "/orders", json_body=payload)

    order_code = str(api_res.get("order_code") or ref)
    status = str(api_res.get("status") or "processing")
    cost_price = float(api_res.get("price") or pkg.get("cost_price") or 0)
    sell_price = float(pkg.get("price") or calc_sell_price(cost_price, profit_type, profit_value))
    now = time.time()

    with get_db() as conn:
        existing = db_fetchone(conn, "SELECT order_code FROM orders WHERE order_code = ?", (order_code,))
        if existing:
            db_execute(conn, "UPDATE orders SET status = ? WHERE order_code = ?", (status, order_code))
        else:
            db_execute(
                conn,
                """
                INSERT INTO orders (
                    order_code, reference, game_slug, game_name, package_id, package_name,
                    player_id, server_id, nickname, cost_price, sell_price, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_code,
                    ref,
                    formatted["slug"],
                    formatted["name"],
                    int(req.package_id),
                    pkg["name"],
                    player_id,
                    server_id,
                    (req.nickname or "").strip(),
                    cost_price,
                    sell_price,
                    status,
                    now,
                ),
            )

    return {
        "order_code": order_code,
        "reference": ref,
        "status": status,
        "game": formatted["name"],
        "package": pkg["name"],
        "player_id": player_id,
        "server_id": server_id,
        "nickname": (req.nickname or "").strip(),
        "price": sell_price,
        "created_at": now,
    }


@app.get("/api/store/order/{order_code}")
async def public_check_order(order_code: str):
    code = order_code.strip()
    if not code:
        raise HTTPException(status_code=400, detail="សូមបញ្ចូលលេខវិក្កយបត្រ")

    live_data = None
    try:
        live_data = await call_khmer_topup("GET", f"/orders/{code}")
    except HTTPException:
        live_data = None

    with get_db() as conn:
        local_row = db_fetchone(conn, "SELECT * FROM orders WHERE order_code = ?", (code,))
        if live_data and local_row:
            new_status = str(live_data.get("status") or local_row["status"])
            db_execute(conn, "UPDATE orders SET status = ? WHERE order_code = ?", (new_status, code))
            local_row["status"] = new_status

    if local_row:
        return {
            "order_code": local_row["order_code"],
            "status": local_row["status"],
            "game": local_row["game_name"],
            "package": local_row["package_name"],
            "player_id": local_row["player_id"],
            "server_id": local_row["server_id"],
            "nickname": local_row["nickname"],
            "price": local_row["sell_price"],
            "created_at": local_row["created_at"],
        }

    if live_data:
        return {
            "order_code": live_data.get("order_code", code),
            "status": live_data.get("status", "processing"),
            "game": live_data.get("game", ""),
            "package": live_data.get("package", ""),
            "player_id": live_data.get("player_id", ""),
            "server_id": live_data.get("server_id", ""),
            "nickname": "",
            "price": live_data.get("price", 0),
            "created_at": live_data.get("created_at", time.time()),
        }

    raise HTTPException(status_code=404, detail="រកមិនឃើញវិក្កយបត្រនេះទេ")


@app.get("/api/store/orders")
async def public_list_orders(q: str = ""):
    query = q.strip()
    with get_db() as conn:
        if query:
            like = f"%{query}%"
            rows = db_fetchall(
                conn,
                """
                SELECT order_code, game_name, package_name, player_id, server_id, nickname, sell_price, status, created_at
                FROM orders
                WHERE order_code LIKE ? OR player_id LIKE ?
                ORDER BY created_at DESC LIMIT 30
                """,
                (like, like),
            )
        else:
            rows = db_fetchall(
                conn,
                """
                SELECT order_code, game_name, package_name, player_id, server_id, nickname, sell_price, status, created_at
                FROM orders
                ORDER BY created_at DESC LIMIT 20
                """,
            )
    return {
        "orders": [
            {
                "order_code": r["order_code"],
                "game": r["game_name"],
                "package": r["package_name"],
                "player_id": r["player_id"],
                "server_id": r["server_id"],
                "nickname": r["nickname"],
                "price": r["sell_price"],
                "status": r["status"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    }


# ============================================================
# Admin Panel Endpoints
# ============================================================

@app.post("/api/admin/login")
async def admin_login(req: LoginReq):
    saved_hash = get_setting("admin_password_hash", hash_password(DEFAULT_ADMIN_PASSWORD))
    if hash_password(req.password.strip()) != saved_hash:
        raise HTTPException(status_code=401, detail="ពាក្យសម្ងាត់ Admin មិនត្រឹមត្រូវទេ")
    token = secrets.token_hex(32)
    with get_db() as conn:
        db_execute(conn, "INSERT INTO admin_sessions (token, created_at) VALUES (?, ?)", (token, time.time()))
    return {"token": token, "status": "ok"}


@app.get("/api/admin/config")
async def admin_get_config(x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    api_key = get_setting("api_key", "")
    profit_type = get_setting("profit_type", "fixed")
    profit_value = float(get_setting("profit_value", "0.10") or 0)
    with get_db() as conn:
        g_cnt = int((db_fetchone(conn, "SELECT COUNT(*) AS cnt FROM games") or {}).get("cnt") or 0)
        o_cnt = int((db_fetchone(conn, "SELECT COUNT(*) AS cnt FROM orders") or {}).get("cnt") or 0)
        p_row = db_fetchone(
            conn,
            "SELECT COALESCE(SUM(sell_price - cost_price), 0) AS total_profit FROM orders WHERE status != 'refunded'",
        )
        total_profit = round(float((p_row or {}).get("total_profit") or 0), 2)

    masked = ""
    if api_key:
        masked = api_key[:6] + "••••••••" + api_key[-4:] if len(api_key) > 12 else "••••••••"

    return {
        "has_api_key": bool(api_key),
        "masked_api_key": masked,
        "profit_type": profit_type,
        "profit_value": profit_value,
        "games_count": g_cnt,
        "orders_count": o_cnt,
        "total_profit": total_profit,
        "database": "PostgreSQL" if USE_POSTGRES else "SQLite",
        "persistent": USE_POSTGRES,
    }


@app.post("/api/admin/config")
async def admin_update_config(req: ConfigUpdateReq, x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    if req.api_key is not None:
        set_setting("api_key", req.api_key.strip())
    if req.profit_type in ("fixed", "percent"):
        set_setting("profit_type", req.profit_type)
    if req.profit_value is not None:
        set_setting("profit_value", str(max(float(req.profit_value), 0.0)))
    if req.new_password and len(req.new_password.strip()) >= 4:
        set_setting("admin_password_hash", hash_password(req.new_password.strip()))
    return {"status": "saved"}


@app.get("/api/admin/me")
async def admin_check_balance(x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    data = await call_khmer_topup("GET", "/me")
    return data


@app.get("/api/admin/remote-games")
async def admin_remote_games(x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    data = await call_khmer_topup("GET", "/games")
    remote_list = data.get("games") or []
    with get_db() as conn:
        imported_rows = db_fetchall(conn, "SELECT slug FROM games")
    imported_slugs = {r["slug"] for r in imported_rows}
    for g in remote_list:
        g["imported"] = g.get("slug") in imported_slugs
    return {"games": remote_list, "count": len(remote_list)}


@app.get("/api/admin/games")
async def admin_list_games(x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    profit_type = get_setting("profit_type", "fixed")
    profit_value = float(get_setting("profit_value", "0.10") or 0)
    with get_db() as conn:
        rows = db_fetchall(conn, "SELECT * FROM games ORDER BY sort_order ASC, name ASC")
    return {
        "games": [format_game_row(r, profit_type, profit_value, include_cost=True) for r in rows]
    }


@app.post("/api/admin/games/import-one")
async def admin_import_one(req: ImportOneReq, x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    target_game = req.game
    if not target_game:
        data = await call_khmer_topup("GET", "/games")
        target_game = next((g for g in (data.get("games") or []) if g.get("slug") == req.slug), None)
    if not target_game:
        raise HTTPException(status_code=404, detail="រកមិនឃើញហ្គេមនេះក្នុង API ទេ")

    with get_db() as conn:
        upsert_game_record(conn, target_game)
    return {"status": "imported", "slug": target_game.get("slug"), "name": target_game.get("name")}


@app.post("/api/admin/games/import-all")
async def admin_import_all(x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    data = await call_khmer_topup("GET", "/games")
    remote_list = data.get("games") or []
    with get_db() as conn:
        for g in remote_list:
            upsert_game_record(conn, g)
    return {"status": "imported_all", "count": len(remote_list)}


@app.put("/api/admin/games/{slug}")
async def admin_edit_game(slug: str, req: GameEditReq, x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    with get_db() as conn:
        existing = db_fetchone(conn, "SELECT slug FROM games WHERE slug = ?", (slug,))
        if not existing:
            raise HTTPException(status_code=404, detail="រកមិនឃើញហ្គេមនេះទេ")
        if req.custom_name is not None:
            db_execute(conn, "UPDATE games SET custom_name = ? WHERE slug = ?", (req.custom_name.strip(), slug))
        if req.active is not None:
            db_execute(conn, "UPDATE games SET active = ? WHERE slug = ?", (1 if req.active else 0, slug))
    return {"status": "updated"}


@app.delete("/api/admin/games/{slug}")
async def admin_delete_game(slug: str, x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    with get_db() as conn:
        db_execute(conn, "DELETE FROM games WHERE slug = ?", (slug,))
    return {"status": "deleted"}


@app.delete("/api/admin/games")
async def admin_delete_all_games(x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    with get_db() as conn:
        db_execute(conn, "DELETE FROM games")
    return {"status": "cleared"}


@app.get("/api/admin/backup")
async def admin_export_backup(x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    with get_db() as conn:
        settings_rows = db_fetchall(conn, "SELECT key, value FROM settings")
        games_rows = db_fetchall(conn, "SELECT * FROM games ORDER BY sort_order ASC")
        orders_rows = db_fetchall(conn, "SELECT * FROM orders ORDER BY created_at DESC")
    return {
        "exported_at": time.time(),
        "settings": {r["key"]: r["value"] for r in settings_rows},
        "games": games_rows,
        "orders": orders_rows,
    }


@app.post("/api/admin/restore")
async def admin_restore_backup(req: RestoreBackupReq, x_admin_token: Optional[str] = Header(default=None)):
    verify_admin(x_admin_token)
    with get_db() as conn:
        if req.settings:
            for k, v in req.settings.items():
                if k in ("api_key", "profit_type", "profit_value"):
                    existing = db_fetchone(conn, "SELECT key FROM settings WHERE key = ?", (k,))
                    if existing:
                        db_execute(conn, "UPDATE settings SET value = ? WHERE key = ?", (str(v), k))
                    else:
                        db_execute(conn, "INSERT INTO settings (key, value) VALUES (?, ?)", (k, str(v)))
        if req.games:
            for g in req.games:
                slug = str(g.get("slug") or "").strip()
                if not slug:
                    continue
                pkgs_json = g.get("packages_json")
                if pkgs_json is None:
                    pkgs_json = json.dumps(g.get("packages") or [], ensure_ascii=False)
                existing = db_fetchone(conn, "SELECT slug FROM games WHERE slug = ?", (slug,))
                if existing:
                    db_execute(
                        conn,
                        """
                        UPDATE games SET name=?, custom_name=?, image=?, category=?, id_label=?,
                        server_label=?, packages_json=?, sort_order=?, active=?, updated_at=? WHERE slug=?
                        """,
                        (
                            g.get("name", slug),
                            g.get("custom_name", ""),
                            g.get("image", ""),
                            g.get("category", "Mobile"),
                            g.get("id_label", "Player ID"),
                            g.get("server_label", ""),
                            pkgs_json,
                            int(g.get("sort_order", 0)),
                            int(g.get("active", 1)),
                            float(g.get("updated_at", time.time())),
                            slug,
                        ),
                    )
                else:
                    db_execute(
                        conn,
                        """
                        INSERT INTO games (slug, name, custom_name, image, category, id_label, server_label, packages_json, sort_order, active, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            slug,
                            g.get("name", slug),
                            g.get("custom_name", ""),
                            g.get("image", ""),
                            g.get("category", "Mobile"),
                            g.get("id_label", "Player ID"),
                            g.get("server_label", ""),
                            pkgs_json,
                            int(g.get("sort_order", 0)),
                            int(g.get("active", 1)),
                            float(g.get("updated_at", time.time())),
                        ),
                    )
        if req.orders:
            for o in req.orders:
                code = str(o.get("order_code") or "").strip()
                if not code:
                    continue
                existing = db_fetchone(conn, "SELECT order_code FROM orders WHERE order_code = ?", (code,))
                if not existing:
                    db_execute(
                        conn,
                        """
                        INSERT INTO orders (
                            order_code, reference, game_slug, game_name, package_id, package_name,
                            player_id, server_id, nickname, cost_price, sell_price, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            code,
                            o.get("reference", ""),
                            o.get("game_slug", ""),
                            o.get("game_name", ""),
                            int(o.get("package_id", 0)),
                            o.get("package_name", ""),
                            o.get("player_id", ""),
                            o.get("server_id", ""),
                            o.get("nickname", ""),
                            float(o.get("cost_price", 0)),
                            float(o.get("sell_price", 0)),
                            o.get("status", "completed"),
                            float(o.get("created_at", time.time())),
                        ),
                    )
    return {"status": "restored"}


# Optional direct proxy endpoint if needed
@app.api_route("/api/v1/{path:path}", methods=["GET", "POST", "OPTIONS"])
async def direct_proxy(path: str, request: Request):
    if request.method == "OPTIONS":
        return Response(status_code=204)
    key = request.headers.get("x-api-key") or ""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        key = auth[7:].strip()
    if not key:
        key = get_setting("api_key", "")
    headers = {"Accept": "application/json", "Authorization": f"Bearer {key}", "X-API-Key": key}
    if request.headers.get("content-type"):
        headers["Content-Type"] = request.headers["content-type"]
    body = await request.body() if request.method == "POST" else None
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.request(
            method=request.method,
            url=f"{KHMER_TOPUP_BASE}/{path.lstrip('/')}",
            headers=headers,
            params=dict(request.query_params),
            content=body,
        )
    return Response(content=resp.content, status_code=resp.status_code, media_type=resp.headers.get("content-type", "application/json"))
