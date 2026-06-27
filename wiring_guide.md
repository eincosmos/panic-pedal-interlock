# BRAHMA Hardware Wiring Guide
## Prototype Demo Rig — Hackathon Build

---

## COMPONENT LIST

| Qty | Part              | Purpose                       | Source      |
|-----|-------------------|-------------------------------|-------------|
| 1   | Arduino UNO Q     | SCRAM Controller (Node 1)     | Arduino.cc  |
| 1   | Arduino Uno       | PWM Throttle Simulator        | Arduino.cc  |
| 4   | FSR402            | Force-sensitive resistors     | Adafruit    |
| 3   | TTP223            | Capacitive touch sensors      | AliExpress  |
| 1   | ADXL345 breakout  | 3-axis accelerometer          | Adafruit    |
| 1   | G3MB-202P SSR     | Solid-state relay (5V ctrl)   | Omron       |
| 1   | Oscilloscope (2ch)| Show relay cut on waveform    | Demo table  |
| 1   | Copilot+ PC       | NPU Node (Hexagon)            | Qualcomm    |
| 1   | Android phone     | Mobile alert node             | Any         |
| 4   | 10kΩ resistors    | FSR voltage dividers          | Any         |
| 1   | 5V DC supply      | Power SSR control circuit     | Any         |
| 1   | Pedal rig frame   | Physical demo platform        | 3D print    |

---

## WIRING DIAGRAM

```
┌─────────────────────────────────────────────────────────────────┐
│                    BRAHMA PROTOTYPE RIG                         │
└─────────────────────────────────────────────────────────────────┘

ACCELERATOR PEDAL CLUSTER:
┌──────────────────────────┐
│  FSR402 (Left pad) ──────┼──[10kΩ to GND]──→ Arduino UNO Q A0
│  FSR402 (Right pad) ─────┼──[10kΩ to GND]──→ Arduino UNO Q A1
│  TTP223 (Left edge) ─────┼──────────────────→ Arduino UNO Q D3 (PROX_LEFT)
│  TTP223 (Right edge)─────┼──────────────────→ Arduino UNO Q D4 (PROX_RIGHT)
│  TTP223 (Center gap) ────┼──────────────────→ Arduino UNO Q D5 (PROX_GAP)
└──────────────────────────┘

BRAKE PEDAL:
┌──────────────────────────┐
│  FSR402 (Left pad) ──────┼──[10kΩ to GND]──→ Arduino UNO Q A2
│  FSR402 (Right pad) ─────┼──[10kΩ to GND]──→ Arduino UNO Q A3
└──────────────────────────┘

ADXL345 (Shock / stomp corroboration):
  VCC ──→ 3.3V
  GND ──→ GND
  SCL ──→ Arduino UNO Q A5 (I2C SCL)
  SDA ──→ Arduino UNO Q A4 (I2C SDA)
  INT1 ──→ Arduino UNO Q D2 (Shock interrupt, INT0)

G3MB-202P SOLID STATE RELAY:
  Control+ ──→ Arduino UNO Q D7 (RELAY_PIN, HIGH=closed, LOW=open)
  Control- ──→ GND
  Load terminal 1 ──→ PWM Simulator (Arduino Uno) Pin 9 OUTPUT
  Load terminal 2 ──→ Oscilloscope Ch2 input + downstream "ECU" indicator

PWM THROTTLE SIMULATOR (Arduino Uno — second unit):
  Pin 9 ──→ SSR Load terminal 1 (signal source)
  Also ──→ Oscilloscope Ch1 input (before relay)
  GND ──→ common GND with SCRAM controller

UART (SCRAM → NPU Node):
  Arduino UNO Q TX (D1) ──→ USB-UART adapter RX ──→ Copilot+ PC USB
  Arduino UNO Q RX (D0) ──→ USB-UART adapter TX
  (Or direct USB if using Arduino UNO Q native USB CDC)

POWER:
  Arduino UNO Q ──→ USB from PC or 5V supply
  Arduino Uno ────→ USB from PC or 5V supply
  G3MB-202P ──────→ 5V from Arduino UNO Q 5V pin
  ADXL345 ────────→ 3.3V from Arduino UNO Q

OSCILLOSCOPE CHANNELS:
  Ch1 (Yellow): PWM signal BEFORE relay (continuously shows 50Hz throttle)
  Ch2 (Blue):   PWM signal AFTER relay (flatlines when SCRAM fires)
  Trigger:      Ch2 falling edge (captures the moment of SCRAM)
```

---

## FSR402 VOLTAGE DIVIDER CIRCUIT

```
5V ──────────────────────┐
                         │
                      [FSR402]  ← foot pressure changes resistance (30kΩ→1kΩ)
                         │
Arduino ADC pin ─────────┤
                         │
                     [10kΩ]     ← fixed resistor to GND
                         │
GND ─────────────────────┘

At rest (no pressure): FSR ≈ ∞Ω → ADC reads ~0
Full pressure:         FSR ≈ 1kΩ → ADC reads ~5V * 10k/(1k+10k) ≈ 4.5V → ADC ~921
```

---

## TTP223 CAPACITIVE TOUCH MODULE

```
VCC → 3.3V or 5V
GND → GND
SIG → Arduino digital pin (INPUT)
  When finger/foot present: SIG = HIGH
  When absent:              SIG = LOW (with internal pull-down)

PLACEMENT ON PEDAL:
  TTP223 #1 — LEFT EDGE of accelerator   → D3
  TTP223 #2 — RIGHT EDGE of accelerator  → D4
  TTP223 #3 — GAP between pedals         → D5

  Panic slip: foot comes from brake → catches LEFT EDGE first
  Normal stomp: foot approaches from above → contacts CENTER/RIGHT
```

---

## DEMO CALIBRATION PROCEDURE

1. Power on SCRAM controller (Arduino UNO Q)
2. Wait for "BRAHMA:CALIBRATING" on serial monitor
3. DO NOT touch pedals during 5-second calibration (100 samples @ 10ms)
4. Watch for "BRAHMA:READY" — thresholds are now relative to resting baseline
5. Power on PWM simulator (second Arduino Uno)
6. Connect oscilloscope: Ch1 to sim output, Ch2 to relay output
7. Start NPU node: `python brahma_npu_node.py`
8. Open mobile app on Android phone (same WiFi as Copilot+ PC)

## DEMO TRIGGER PROCEDURE

To demonstrate PANIC event (should trigger SCRAM):
  1. Press BRAKE FSR firmly (simulate foot on brake)
  2. While still pressing brake, RAPIDLY slam ACCELERATOR FSR + left TTP223
  3. Observe: oscilloscope Ch2 goes flat within 50ms
  4. NPU node terminal shows CONFIRM/RELEASE decision
  5. Mobile app shows red overlay

To demonstrate NORMAL event (should NOT trigger):
  1. Do NOT press brake first
  2. Rapidly press accelerator center/right (right TTP223)
  3. SCRAM should NOT fire — oscilloscope Ch2 continues showing PWM
```

---

## KNOWN WIRING PITFALLS

- **FSR polarity**: FSR402 has no polarity but ensure consistent orientation
- **SSR control voltage**: G3MB-202P needs 5V logic; do NOT use 3.3V MCU directly
- **UART TX/RX cross**: Arduino TX → adapter RX, Arduino RX → adapter TX (crossed)
- **Common GND**: All three boards (UNO Q, Uno, PC USB adapter) must share GND
- **Oscilloscope probe ground clips**: Connect to SAME GND as circuit
- **TTP223 sensitivity**: Some modules have AHLB pad solder bridge for active-low; check your module
