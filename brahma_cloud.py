"""
BRAHMA — Cloud Node (Node 4)
Fleet panic event aggregation and hotspot mapping.

FastAPI server that:
  - Receives SCRAM events from NPU nodes (HTTPS POST)
  - Stores events in SQLite (demo) / PostgreSQL (production)
  - Exposes REST API for fleet dashboard
  - Computes panic hotspot heatmap (lat/lon grid)
  - Triggers OTA model retraining when new labeled data arrives

NOT on critical SCRAM path — all latency is tolerable.
"""

from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from datetime import datetime
from typing import Optional
import sqlite3
import json
import asyncio
from pathlib import Path
import uvicorn

app = FastAPI(title="BRAHMA Cloud Node", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

DB_PATH = Path("brahma_fleet.db")

# ─────────────────────────────────────────────
# DATABASE SETUP
# ─────────────────────────────────────────────
def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS scram_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at   TEXT NOT NULL,
            vehicle_id    TEXT,
            latitude      REAL,
            longitude     REAL,
            timestamp     TEXT,
            df_dt_raw     INTEGER,
            brake_force   INTEGER,
            prox_flags    INTEGER,
            left_edge     INTEGER,
            right_edge    INTEGER,
            gap           INTEGER,
            npu_decision  TEXT,
            npu_prob      REAL,
            latency_ms    REAL,
            labeled       INTEGER DEFAULT 0,  -- 1 = human-labeled for retraining
            label         INTEGER             -- 0=false_alarm, 1=true_panic
        )
    """)
    con.execute("""
        CREATE INDEX IF NOT EXISTS idx_vehicle ON scram_events(vehicle_id);
    """)
    con.execute("""
        CREATE INDEX IF NOT EXISTS idx_decision ON scram_events(npu_decision);
    """)
    con.commit()
    con.close()

init_db()

def get_db():
    return sqlite3.connect(DB_PATH)

# ─────────────────────────────────────────────
# SCHEMAS
# ─────────────────────────────────────────────
class ScramEventIn(BaseModel):
    vehicle_id:   Optional[str] = "DEMO_VEHICLE_001"
    latitude:     Optional[float] = None
    longitude:    Optional[float] = None
    timestamp:    str
    df_dt_raw:    int
    brake_force:  int
    prox_flags:   int
    left_edge:    bool
    right_edge:   bool
    gap:          bool
    npu_decision: str
    npu_prob:     float
    latency_ms:   float

class LabelIn(BaseModel):
    label: int  # 0 = false alarm, 1 = true panic

class HotspotQuery(BaseModel):
    grid_size_deg: float = 0.01   # ~1km grid cells
    min_events:    int   = 3      # Minimum events to show hotspot

# ─────────────────────────────────────────────
# ENDPOINTS
# ─────────────────────────────────────────────

@app.post("/api/events", status_code=201)
async def receive_event(event: ScramEventIn, bg: BackgroundTasks):
    """Receive SCRAM event from NPU node."""
    con = get_db()
    cur = con.execute("""
        INSERT INTO scram_events
        (received_at, vehicle_id, latitude, longitude, timestamp,
         df_dt_raw, brake_force, prox_flags, left_edge, right_edge, gap,
         npu_decision, npu_prob, latency_ms)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        datetime.utcnow().isoformat(),
        event.vehicle_id, event.latitude, event.longitude,
        event.timestamp, event.df_dt_raw, event.brake_force,
        event.prox_flags, int(event.left_edge), int(event.right_edge),
        int(event.gap), event.npu_decision, event.npu_prob, event.latency_ms
    ))
    event_id = cur.lastrowid
    con.commit()
    con.close()
    return {"id": event_id, "status": "stored"}


@app.get("/api/events")
async def list_events(limit: int = 100, vehicle_id: Optional[str] = None):
    """List recent SCRAM events."""
    con = get_db()
    if vehicle_id:
        rows = con.execute(
            "SELECT * FROM scram_events WHERE vehicle_id=? ORDER BY id DESC LIMIT ?",
            (vehicle_id, limit)
        ).fetchall()
    else:
        rows = con.execute(
            "SELECT * FROM scram_events ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    cols = [d[0] for d in con.execute("PRAGMA table_info(scram_events)").fetchall()]
    con.close()
    return [dict(zip(cols, r)) for r in rows]


@app.get("/api/stats")
async def fleet_stats():
    """Fleet-wide SCRAM statistics."""
    con = get_db()
    total     = con.execute("SELECT COUNT(*) FROM scram_events").fetchone()[0]
    confirmed = con.execute("SELECT COUNT(*) FROM scram_events WHERE npu_decision='CONFIRM'").fetchone()[0]
    released  = con.execute("SELECT COUNT(*) FROM scram_events WHERE npu_decision='RELEASE'").fetchone()[0]
    uncertain = con.execute("SELECT COUNT(*) FROM scram_events WHERE npu_decision='UNCERTAIN'").fetchone()[0]
    avg_lat   = con.execute("SELECT AVG(latency_ms) FROM scram_events").fetchone()[0]
    avg_prob  = con.execute("SELECT AVG(npu_prob) FROM scram_events WHERE npu_decision='CONFIRM'").fetchone()[0]
    vehicles  = con.execute("SELECT COUNT(DISTINCT vehicle_id) FROM scram_events").fetchone()[0]
    con.close()
    return {
        "total_events":      total,
        "confirmed_panics":  confirmed,
        "false_alarms":      released,
        "uncertain":         uncertain,
        "false_alarm_rate":  released / total if total > 0 else 0,
        "avg_npu_latency_ms": round(avg_lat or 0, 2),
        "avg_panic_prob":    round(avg_prob or 0, 3),
        "vehicles_reporting": vehicles,
    }


@app.get("/api/hotspots")
async def panic_hotspots(grid_size_deg: float = 0.01, min_events: int = 2):
    """
    Compute panic event hotspot heatmap.
    Groups events by lat/lon grid cell.
    Returns cells with >= min_events CONFIRM decisions.
    """
    con = get_db()
    rows = con.execute("""
        SELECT latitude, longitude, COUNT(*) as cnt
        FROM scram_events
        WHERE npu_decision='CONFIRM'
          AND latitude IS NOT NULL
          AND longitude IS NOT NULL
        GROUP BY
          ROUND(latitude / ?, 0),
          ROUND(longitude / ?, 0)
        HAVING cnt >= ?
        ORDER BY cnt DESC
    """, (grid_size_deg, grid_size_deg, min_events)).fetchall()
    con.close()
    return [
        {"lat": r[0], "lon": r[1], "count": r[2]}
        for r in rows
    ]


@app.post("/api/events/{event_id}/label")
async def label_event(event_id: int, label_in: LabelIn, bg: BackgroundTasks):
    """Human-label an event for model retraining."""
    if label_in.label not in (0, 1):
        raise HTTPException(status_code=400, detail="label must be 0 or 1")
    con = get_db()
    con.execute(
        "UPDATE scram_events SET labeled=1, label=? WHERE id=?",
        (label_in.label, event_id)
    )
    con.commit()
    labeled_count = con.execute(
        "SELECT COUNT(*) FROM scram_events WHERE labeled=1"
    ).fetchone()[0]
    con.close()

    # Trigger retraining if we have enough new labels
    if labeled_count % 100 == 0:
        bg.add_task(trigger_retraining, labeled_count)

    return {"id": event_id, "label": label_in.label, "total_labeled": labeled_count}


async def trigger_retraining(n_labeled: int):
    """
    Background task: export labeled data and kick off model retraining.
    In production: submit to Qualcomm AI Cloud 100 training job.
    """
    print(f"[CLOUD] Triggering retraining with {n_labeled} labeled samples")
    con = get_db()
    rows = con.execute("""
        SELECT df_dt_raw, brake_force, left_edge, right_edge, gap, label
        FROM scram_events WHERE labeled=1
    """).fetchall()
    con.close()
    data = [{"df_dt_raw": r[0], "brake_force": r[1], "left_edge": r[2],
             "right_edge": r[3], "gap": r[4], "label": r[5]} for r in rows]
    export_path = Path(f"retrain_data_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.json")
    with open(export_path, "w") as f:
        json.dump(data, f)
    print(f"[CLOUD] Training data exported to {export_path}")
    # TODO: POST to QAI Cloud 100 training endpoint


@app.get("/health")
async def health():
    return {"status": "ok", "node": "brahma-cloud", "version": "2.0.0"}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")
