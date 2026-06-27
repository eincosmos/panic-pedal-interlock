"""
BRAHMA — NPU Confirmation Node (Node 2)
Target: Windows Copilot+ PC with Qualcomm Hexagon NPU

Receives UART event frames from SCRAM controller.
Runs panic classifier on QNN/ONNX runtime (Hexagon NPU delegate).
Sends RELEASE or CONFIRM back over UART.
Pushes event to mobile node via BLE / WebSocket.
Pushes event to cloud node via HTTPS.

UART FRAME PROTOCOL (8 bytes):
  [0] 0xBB  magic
  [1] event_type: 0x01=SCRAM, 0x02=RELEASE, 0x03=HEARTBEAT
  [2-3] dF_dt (uint16, big-endian)
  [4-5] brake_force (uint16, big-endian)
  [6] prox_flags (bit0=left_edge, bit1=right_edge, bit2=gap)
  [7] XOR checksum

TIMING REQUIREMENT:
  UART frame receive: ~0.08ms
  NPU inference:      <15ms (QNN INT8 on Hexagon X Elite)
  UART response:      ~0.08ms
  TOTAL:              <20ms for NPU path
  SCRAM auto-release: 2000ms fallback
"""

import serial
import struct
import threading
import time
import json
import asyncio
import aiohttp
import numpy as np
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path

# ─────────────────────────────────────────────
# CONFIGURATION
# ─────────────────────────────────────────────
UART_PORT        = "COM3"       # Adjust for your system (Linux: /dev/ttyUSB0)
UART_BAUD        = 115200
UART_FRAME_LEN   = 8
UART_MAGIC       = 0xBB

EVENT_SCRAM      = 0x01
EVENT_RELEASE    = 0x02
EVENT_HEARTBEAT  = 0x03

CLOUD_ENDPOINT   = "https://your-cloud-node.example.com/api/events"
MOBILE_WS_PORT   = 8765         # WebSocket server for mobile node

# QNN / ONNX model path (INT8 quantized, Hexagon NPU delegate)
MODEL_PATH       = Path("models/brahma_panic_classifier.onnx")

# Decision thresholds — tuned on synthetic dataset
# False positive cost >> false negative cost in automotive safety
PANIC_CONFIRM_THRESHOLD  = 0.85   # >85% panic probability → CONFIRM SCRAM
PANIC_RELEASE_THRESHOLD  = 0.40   # <40% → RELEASE immediately

# ─────────────────────────────────────────────
# EVENT DATA MODEL
# ─────────────────────────────────────────────
@dataclass
class ScramEvent:
    timestamp:    str
    df_dt_raw:    int        # Raw ADC units/sample from ISR
    brake_force:  int        # Raw ADC units
    prox_flags:   int        # Bit field
    left_edge:    bool
    right_edge:   bool
    gap:          bool
    npu_decision: str        # "CONFIRM" | "RELEASE" | "TIMEOUT"
    npu_prob:     float      # Panic probability from classifier
    latency_ms:   float      # Time from UART receipt to UART response

    @classmethod
    def from_frame(cls, frame: bytes) -> "ScramEvent":
        df_dt     = (frame[2] << 8) | frame[3]
        brake_f   = (frame[4] << 8) | frame[5]
        prox      = frame[6]
        return cls(
            timestamp   = datetime.utcnow().isoformat(),
            df_dt_raw   = df_dt,
            brake_force = brake_f,
            prox_flags  = prox,
            left_edge   = bool(prox & 0x01),
            right_edge  = bool(prox & 0x02),
            gap         = bool(prox & 0x04),
            npu_decision = "PENDING",
            npu_prob     = 0.0,
            latency_ms   = 0.0,
        )

# ─────────────────────────────────────────────
# NPU CLASSIFIER (QNN / ONNX with Hexagon delegate)
# Falls back to CPU ONNX if NPU not available.
# ─────────────────────────────────────────────
class PanicClassifier:
    """
    Feature vector (5 floats, normalized):
      [0] dF_dt_norm          — normalized force rate (0–1)
      [1] brake_force_norm    — normalized brake force (0–1)
      [2] left_edge_bit       — 0.0 or 1.0
      [3] right_edge_bit      — 0.0 or 1.0
      [4] gap_bit             — 0.0 or 1.0

    Output: [panic_prob, normal_prob] — softmax pair
    Model: 3-layer MLP (32→16→2), INT8 quantized for Hexagon NPU
    Inference target: <10ms on Hexagon X Elite
    """
    DF_DT_MAX    = 1023.0   # ADC units/sample — full scale
    BRAKE_MAX    = 1023.0

    def __init__(self, model_path: Path):
        self.session = None
        self._load_model(model_path)

    def _load_model(self, path: Path):
        try:
            import onnxruntime as ort
            # Try Hexagon NPU EP first
            providers = ["QNNExecutionProvider", "CPUExecutionProvider"]
            provider_options = [
                {
                    "backend_path": "QnnHtp.dll",   # Windows Hexagon EP
                    "htp_performance_mode": "burst",
                    "enable_htp_fp16_precision": "0",  # Force INT8
                },
                {}
            ]
            try:
                self.session = ort.InferenceSession(
                    str(path),
                    providers=providers,
                    provider_options=provider_options
                )
                print(f"[NPU] Loaded model on: {self.session.get_providers()}")
            except Exception:
                # Fallback: CPU
                self.session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
                print("[NPU] WARNING: Running on CPU — Hexagon EP unavailable")
            self.input_name = self.session.get_inputs()[0].name
        except ImportError:
            print("[NPU] WARNING: onnxruntime not installed — using heuristic fallback")
            self.session = None

    def predict(self, df_dt: int, brake_force: int,
                left_edge: bool, right_edge: bool, gap: bool) -> float:
        """Returns panic probability (0.0 – 1.0)"""
        if self.session is None:
            return self._heuristic_fallback(df_dt, brake_force, left_edge, right_edge)

        features = np.array([[
            df_dt       / self.DF_DT_MAX,
            brake_force / self.BRAKE_MAX,
            float(left_edge),
            float(right_edge),
            float(gap),
        ]], dtype=np.float32)

        outputs = self.session.run(None, {self.input_name: features})
        panic_prob = float(outputs[0][0][0])   # First output, first batch, panic class
        return panic_prob

    def _heuristic_fallback(self, df_dt, brake_force, left_edge, right_edge) -> float:
        """
        Rule-based classifier for demo if ONNX not installed.
        Mirrors the ISR AND gate — if all three conditions true, high confidence.
        """
        score = 0.0
        if df_dt > 150:      score += 0.5   # ~75% of full threshold
        if brake_force > 8:  score += 0.25
        if left_edge and not right_edge: score += 0.35
        return min(score, 1.0)

# ─────────────────────────────────────────────
# WEBSOCKET SERVER (for mobile node)
# ─────────────────────────────────────────────
connected_ws_clients = set()

async def ws_handler(websocket, path):
    connected_ws_clients.add(websocket)
    try:
        await websocket.wait_closed()
    finally:
        connected_ws_clients.discard(websocket)

async def ws_broadcast(event: ScramEvent):
    if connected_ws_clients:
        payload = json.dumps(asdict(event))
        await asyncio.gather(*[ws.send(payload) for ws in connected_ws_clients])

# ─────────────────────────────────────────────
# CLOUD PUSH (async)
# ─────────────────────────────────────────────
async def push_to_cloud(event: ScramEvent, session: aiohttp.ClientSession):
    try:
        async with session.post(
            CLOUD_ENDPOINT,
            json=asdict(event),
            timeout=aiohttp.ClientTimeout(total=5.0)
        ) as resp:
            if resp.status != 200:
                print(f"[CLOUD] HTTP {resp.status}")
    except Exception as e:
        print(f"[CLOUD] Push failed: {e}")

# ─────────────────────────────────────────────
# UART FRAME PARSER
# ─────────────────────────────────────────────
def verify_checksum(frame: bytes) -> bool:
    if len(frame) != UART_FRAME_LEN:
        return False
    ck = 0
    for b in frame[:7]:
        ck ^= b
    return ck == frame[7]

def parse_frame(frame: bytes) -> tuple[int, int, int, int]:
    """Returns (event_type, df_dt, brake_force, prox_flags)"""
    event     = frame[1]
    df_dt     = (frame[2] << 8) | frame[3]
    brake_f   = (frame[4] << 8) | frame[5]
    prox      = frame[6]
    return event, df_dt, brake_f, prox

# ─────────────────────────────────────────────
# MAIN NPU NODE
# ─────────────────────────────────────────────
class BrahmaNPUNode:
    def __init__(self):
        self.classifier = PanicClassifier(MODEL_PATH)
        self.event_log  = []
        self.ser        = None
        self._running   = False

    def open_uart(self):
        self.ser = serial.Serial(
            UART_PORT, UART_BAUD,
            timeout=0.1,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE
        )
        print(f"[UART] Opened {UART_PORT} @ {UART_BAUD}")

    def send_release(self):
        """Send RELEASE command to SCRAM controller."""
        frame = bytes([UART_MAGIC, EVENT_RELEASE, 0, 0, 0, 0, 0])
        ck = 0
        for b in frame:
            ck ^= b
        self.ser.write(frame + bytes([ck]))
        print("[UART] → RELEASE sent")

    def process_scram_event(self, frame: bytes) -> ScramEvent:
        t0 = time.perf_counter()
        event_type, df_dt, brake_force, prox = parse_frame(frame)

        ev = ScramEvent.from_frame(frame)

        # Run NPU inference
        panic_prob = self.classifier.predict(
            df_dt, brake_force,
            ev.left_edge, ev.right_edge, ev.gap
        )
        ev.npu_prob = panic_prob

        if panic_prob < PANIC_RELEASE_THRESHOLD:
            ev.npu_decision = "RELEASE"
            self.send_release()
            print(f"[NPU] RELEASE — panic_prob={panic_prob:.3f} (false alarm)")
        elif panic_prob > PANIC_CONFIRM_THRESHOLD:
            ev.npu_decision = "CONFIRM"
            print(f"[NPU] CONFIRM SCRAM — panic_prob={panic_prob:.3f}")
            # Do NOT send release — SCRAM holds
        else:
            ev.npu_decision = "UNCERTAIN"
            print(f"[NPU] UNCERTAIN — panic_prob={panic_prob:.3f}, holding for 2s auto-release")

        ev.latency_ms = (time.perf_counter() - t0) * 1000
        print(f"[NPU] Inference latency: {ev.latency_ms:.2f}ms")
        self.event_log.append(ev)
        return ev

    def run(self):
        self.open_uart()
        self._running = True
        buf = bytearray()

        print("[BRAHMA NPU NODE] Listening for SCRAM events...")

        async def _async_main():
            import websockets
            async with aiohttp.ClientSession() as http_session:
                ws_server = await websockets.serve(ws_handler, "0.0.0.0", MOBILE_WS_PORT)
                print(f"[WS] Mobile node WebSocket on ws://0.0.0.0:{MOBILE_WS_PORT}")

                while self._running:
                    # Drain UART RX
                    waiting = self.ser.in_waiting
                    if waiting > 0:
                        buf.extend(self.ser.read(waiting))

                    # Find and consume frames
                    while len(buf) >= UART_FRAME_LEN:
                        # Scan for magic byte
                        magic_idx = -1
                        for i in range(len(buf)):
                            if buf[i] == UART_MAGIC:
                                magic_idx = i
                                break
                        if magic_idx < 0:
                            buf.clear()
                            break
                        if magic_idx > 0:
                            del buf[:magic_idx]
                        if len(buf) < UART_FRAME_LEN:
                            break

                        frame = bytes(buf[:UART_FRAME_LEN])
                        del buf[:UART_FRAME_LEN]

                        if not verify_checksum(frame):
                            print(f"[UART] Checksum error: {frame.hex()}")
                            continue

                        event_type = frame[1]
                        if event_type == EVENT_SCRAM:
                            ev = self.process_scram_event(frame)
                            await ws_broadcast(ev)
                            await push_to_cloud(ev, http_session)
                        elif event_type == EVENT_HEARTBEAT:
                            pass  # Silently ACK
                        elif event_type == EVENT_RELEASE:
                            print("[UART] ← SCRAM auto-released (2s timeout)")

                    await asyncio.sleep(0.001)  # 1ms poll loop

        try:
            asyncio.run(_async_main())
        except KeyboardInterrupt:
            print("\n[NPU NODE] Shutting down")
            self._running = False
        finally:
            if self.ser and self.ser.is_open:
                self.ser.close()
            # Dump event log
            if self.event_log:
                log_path = Path(f"brahma_events_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.json")
                with open(log_path, "w") as f:
                    json.dump([asdict(e) for e in self.event_log], f, indent=2)
                print(f"[LOG] Events saved to {log_path}")


if __name__ == "__main__":
    node = BrahmaNPUNode()
    node.run()
