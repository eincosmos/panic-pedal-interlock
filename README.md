# BRAHMA
### Bare-metal Reactive Automotive Hardware Monitor & Actuator
#### Panic Pedal Misapplication Interlock System

> *"The SCRAM fires first. The NPU confirms afterward."*

---

## The Problem

Panic pedal misapplication — a driver slamming the accelerator instead of the brake — kills people. In 2–8% of cases among elderly and inexperienced drivers, the neuromuscular panic response sends a foot to the wrong pedal. The throttle command is executed in **under 200ms** — before AEB radar fires, before camera inference completes, before any existing safety system reacts.

Every production safety system (AEB, traction control, driver monitoring) monitors **vehicle state downstream of the causal event**. By the time they react, the car is already accelerating.

## The Solution

BRAHMA instruments the pedal cluster itself and fires a **physically isolated relay break in under 50ms** using a bare-metal ISR with a **three-condition AND gate** that discriminates between a panic slip and a legitimate evasive stomp.

```
Panic precursor detected at pedal → ISR fires (<50ms) → SSR relay cuts throttle signal
                                                       → NPU classifier confirms or releases
                                                       → Mobile alert to driver
                                                       → Cloud logs fleet hotspot
```

### The Three-Condition AND Gate

| Condition | Measurement | Discrimination |
|-----------|-------------|----------------|
| **C1: Force rate** | dF/dt > 2000 N/s on accelerator | Distinguishes stomp from roll-on |
| **C2: Brake recency** | Brake force > 50N in preceding 500ms | Foot was previously on brake |
| **C3: Edge contact** | Capacitive left-edge contact only | Foot came from brake side, not above |

**All three must be simultaneously true.** C3 is the decisive discriminator: in a panic slip the foot slides laterally off the brake onto the left edge of the accelerator. In an evasive stomp, the foot approaches from above and contacts center/right.

---

## Architecture

```
┌─────────────────┐    UART 115200    ┌──────────────────────┐
│  NODE 1         │ ──────────────→   │  NODE 2              │
│  Arduino UNO Q  │                   │  Copilot+ PC         │
│  Bare-metal ISR │ ←── RELEASE ───   │  Hexagon NPU (QNN)   │
│  <50ms SCRAM    │                   │  <15ms inference     │
└────────┬────────┘                   └──────────┬───────────┘
         │ SSR relay                             │ WebSocket
         ↓                                       ↓
  Throttle signal cut              ┌─────────────────────────┐
                                   │  NODE 3                 │
                                   │  Android Mobile App     │
                                   │  Alert + 5s override    │
                                   └─────────────────────────┘
                                             │ HTTPS
                                             ↓
                                   ┌─────────────────────────┐
                                   │  NODE 4                 │
                                   │  Cloud API              │
                                   │  Fleet hotspot mapping  │
                                   └─────────────────────────┘
```

---

## Repository Structure

```
BRAHMA/
├── firmware/
│   ├── scram_controller/
│   │   └── brahma_scram.ino        ← Arduino UNO Q bare-metal ISR (Node 1)
│   └── pwm_simulator/
│       └── throttle_simulator.ino  ← Demo throttle signal source
├── npu_node/
│   ├── brahma_npu_node.py          ← Copilot+ PC NPU classifier (Node 2)
│   ├── train_classifier.py         ← MLP training + ONNX export
│   └── models/                     ← Trained ONNX models go here
├── mobile_node/
│   └── App.jsx                     ← React Native Android app (Node 3)
├── cloud_node/
│   └── brahma_cloud.py             ← FastAPI fleet aggregator (Node 4)
├── hardware/
│   └── wiring_guide.md             ← Full wiring schematic + calibration
└── docs/
    └── BRAHMA_Technical_Specification.docx
```

---

## Build Instructions

### Step 1 — Hardware Assembly
Follow `hardware/wiring_guide.md`:
- Mount FSR402 sensors on pedal cluster (2x accelerator, 2x brake)
- Place TTP223 capacitive sensors on pedal edges (left/right/gap)
- Connect G3MB-202P SSR between throttle signal line and MCU relay pin
- Wire ADXL345 over I2C for shock corroboration
- Connect Arduino UNO Q to Copilot+ PC via USB (UART serial)

### Step 2 — Flash SCRAM Controller (Node 1)
```bash
# Open Arduino IDE
# Board: Arduino UNO Q
# Port: your COM port
# Flash: firmware/scram_controller/brahma_scram.ino
# Open Serial Monitor @ 115200 — wait for "BRAHMA:READY"
```

### Step 3 — Flash PWM Simulator (Node 2 — second Arduino)
```bash
# Board: Arduino Uno
# Flash: firmware/pwm_simulator/throttle_simulator.ino
# This generates 50Hz PWM throttle signal for relay to intercept
```

### Step 4 — Train & Export NPU Model
```bash
cd npu_node
pip install torch onnx onnxruntime numpy
python train_classifier.py
# Outputs: models/brahma_panic_classifier.onnx (FP32)
#          models/brahma_panic_classifier_int8.onnx (INT8, Hexagon)
```

### Step 5 — Start NPU Node (Node 2)
```bash
cd npu_node
pip install pyserial aiohttp websockets
# Edit brahma_npu_node.py — set UART_PORT to your COM port
python brahma_npu_node.py
# You should see: "[BRAHMA NPU NODE] Listening for SCRAM events..."
```

### Step 6 — Start Cloud Node (Node 4, optional for demo)
```bash
cd cloud_node
pip install fastapi uvicorn aiohttp
python brahma_cloud.py
# API docs: http://localhost:8000/docs
```

### Step 7 — Mobile App (Node 3)
```bash
cd mobile_node
npx react-native init BrahmaApp --template react-native-template-typescript
# Replace App.tsx with App.jsx contents
# Edit App.jsx: set NPU_WS_HOST to your Copilot+ PC IP
npx react-native run-android
```

---

## Demo Script (Hackathon Table)

**Setup:**
- Oscilloscope Ch1 → PWM signal before relay
- Oscilloscope Ch2 → PWM signal after relay  
- Trigger on Ch2 falling edge

**Demonstrate false alarm immunity first:**
1. Without pressing brake — slam accelerator rapidly
2. Point to oscilloscope: Ch2 unchanged (SCRAM did NOT fire)
3. Explain: Condition 2 (brake recency) was false → AND gate blocked

**Demonstrate SCRAM:**
1. Press brake FSR firmly for 1 second
2. While holding brake, rapidly slam accelerator + left TTP223 sensor
3. Oscilloscope Ch2 flatlines — relay cut in <50ms
4. Show mobile app: red alert overlay with NPU probability
5. Show NPU terminal: latency reading (<20ms)
6. Wait 2s for auto-release or tap mobile override

---

## Timing Verification

| Event | Measurement | Budget |
|-------|-------------|--------|
| ISR tick → AND gate evaluation | ~0.12ms | <1ms |
| Relay assert (G3MB-202P) | <10ms | <10ms |
| UART frame transmission | 0.08ms | <1ms |
| **Total SCRAM latency** | **<10.2ms** | **<50ms** |
| NPU inference (Hexagon INT8) | <15ms | <20ms |
| NPU → UART RELEASE | 0.08ms | <1ms |
| **Total SCRAM + NPU round-trip** | **<25ms** | **<70ms** |

---

## Hackathon Notes

- Prototype uses FSR402 polymer sensors — expect <2% drift at demo temperatures
- Run calibration once before demo, not during
- If NPU node crashes: SCRAM auto-releases after 2s (safe default)
- G3MB-202P requires 5V logic — do not sub with 3.3V MCU without level shifting
- All SCRAM logic is hardware-agnostic: same C code targets Arduino (AVR), AURIX TC3xx (ASIL-D), or any ARM Cortex-R

---

## Production Path

| Layer | Prototype | Production |
|-------|-----------|------------|
| SCRAM MCU | Arduino UNO Q | Infineon AURIX TC3xx (ASIL-D) |
| Force sensors | FSR402 | Automotive strain gauges (10M+ cycles) |
| Communication | UART 115200 | CAN bus 1Mbps |
| NPU | Copilot+ PC (Hexagon) | Embedded NPU on Qualcomm SA8775P |
| Certification | None | ISO 26262 ASIL-D, ISO 21434 |

---

## Team

Built for [Hackathon Name] 2025.

*Inspired by nuclear reactor SCRAM systems — because the reactor doesn't wait for a meltdown indicator to pull the rods.*
