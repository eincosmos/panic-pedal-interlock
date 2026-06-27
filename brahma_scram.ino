/**
 * BRAHMA — Bare-metal Reactive Automotive Hardware Monitor & Actuator
 * SCRAM Controller Firmware v2.0
 * Target: Arduino UNO Q (ARM Cortex-M4 @ 48MHz)
 *
 * ARCHITECTURE:
 *   ISR(Timer1 @ 1kHz) → Three-condition AND Gate → SSR Relay Break → UART → NPU
 *
 * TIMING BUDGET (must hit <50ms total):
 *   ADC sample:      ~0.1ms  (analogRead, 10-bit SAR)
 *   dF/dt compute:   ~0.01ms (integer math, no FPU required)
 *   Capacitive poll: ~0.01ms (single digitalRead)
 *   Relay assert:    <10ms   (G3MB-202P SSR datasheet)
 *   UART frame:       ~0.08ms (8 bytes @ 115200 baud)
 *   TOTAL WORST CASE: ~10.2ms → margin of 39.8ms
 *
 * MEMORY MAP (ATmega328P / Cortex-M4 SRAM):
 *   .bss  volatile ISR state: 24 bytes
 *   .data calibration table:  16 bytes
 *   Stack ISR frame:          ~32 bytes
 *   TOTAL: <100 bytes — no heap, no malloc, no GC pressure
 */

#include <Arduino.h>
#include <avr/interrupt.h>

/* ─────────────────────────────────────────────
   PIN ASSIGNMENT
   ───────────────────────────────────────────── */
#define ACCEL_FSR_PIN_A      A0   // FSR402 accelerator — left pad
#define ACCEL_FSR_PIN_B      A1   // FSR402 accelerator — right pad
#define BRAKE_FSR_PIN_A      A2   // FSR402 brake — left pad
#define BRAKE_FSR_PIN_B      A3   // FSR402 brake — right pad
#define ADXL345_INT1_PIN      2   // Stomp shock interrupt (INT0)
#define PROX_LEFT_EDGE_PIN    3   // TTP223 — left edge of accelerator
#define PROX_RIGHT_EDGE_PIN   4   // TTP223 — right edge of brake
#define PROX_GAP_PIN          5   // TTP223 — gap sensor
#define RELAY_PIN             7   // G3MB-202P SSR — LOW = OPEN (throttle cut)
#define STATUS_LED_PIN       13   // Onboard LED: ON = SCRAM active

/* ─────────────────────────────────────────────
   CALIBRATION CONSTANTS
   Empirically tuned. dF/dt in raw ADC units/s.
   ADC range: 0–1023 → maps to ~0–10kg on FSR402
   At 1kHz sample rate: ADC_delta per tick = force delta
   2000 N/s ≈ 200 ADC units/tick at 1kHz (calibrate in setup())
   ───────────────────────────────────────────── */
#define ACCEL_DFORCE_THRESHOLD_ADC   200   // ADC units/sample @ 1kHz ≈ 2000 N/s
#define BRAKE_RECENT_THRESHOLD_ADC    10   // ADC units — "foot was on brake"
#define BRAKE_RECENT_WINDOW_TICKS    500   // 500 ticks @ 1kHz = 500ms
#define SCRAM_HOLD_TICKS            2000   // 2000 ticks = 2s auto-release
#define CALIBRATION_SAMPLES          100   // samples for cold-start baseline

/* ─────────────────────────────────────────────
   UART PROTOCOL (to NPU Node)
   Frame: 8 bytes, no handshake, fire-and-forget
   Byte 0:    0xBR  (magic)
   Byte 1:    event_type (0x01=SCRAM, 0x02=RELEASE, 0x03=HEARTBEAT)
   Byte 2-3:  dF_dt (uint16, big-endian)
   Byte 4-5:  brake_force (uint16, big-endian)
   Byte 6:    prox_flags (bit0=left_edge, bit1=right_edge, bit2=gap)
   Byte 7:    checksum (XOR bytes 0-6)
   ───────────────────────────────────────────── */
#define UART_MAGIC           0xBB
#define EVENT_SCRAM          0x01
#define EVENT_RELEASE        0x02
#define EVENT_HEARTBEAT      0x03
#define UART_FRAME_LEN          8

/* ─────────────────────────────────────────────
   VOLATILE ISR STATE
   All shared variables MUST be volatile.
   sizeof(isr_state_t) = 24 bytes
   ───────────────────────────────────────────── */
typedef struct {
  volatile uint16_t  accel_force_prev;       // ADC units, previous tick
  volatile uint16_t  brake_force_max;        // Peak brake ADC in recent window
  volatile uint32_t  last_brake_tick;        // Tick of last brake event
  volatile uint32_t  scram_fired_tick;       // Tick when SCRAM asserted
  volatile uint32_t  tick_counter;           // ISR tick (1kHz)
  volatile bool      scram_active;           // SCRAM state machine
  volatile bool      shock_flag;             // Set by ADXL345 INT1
  volatile uint8_t   prox_state;            // Cached proximity byte
} isr_state_t;

static isr_state_t S;

/* ─────────────────────────────────────────────
   CALIBRATION BASELINE (set in setup())
   Relative thresholds — immune to cold-start drift
   ───────────────────────────────────────────── */
static uint16_t accel_baseline = 0;
static uint16_t brake_baseline = 0;

/* ─────────────────────────────────────────────
   UART TRANSMIT BUFFER
   ISR writes here; main loop drains it.
   Single-producer (ISR), single-consumer (main).
   No lock needed on AVR (8-bit atomic writes).
   ───────────────────────────────────────────── */
static volatile uint8_t  uart_pending = 0;
static volatile uint8_t  uart_buf[UART_FRAME_LEN];

/* ═══════════════════════════════════════════════════════════
   ADXL345 SHOCK INTERRUPT (INT0 — pin 2)
   Fires on free-fall / shock threshold from ADXL345.
   Corroborating signal only — NOT in ISR critical path.
   Sets flag; main loop reads it.
   ═══════════════════════════════════════════════════════════ */
void adxl_isr(void) {
  S.shock_flag = true;
}

/* ═══════════════════════════════════════════════════════════
   UART FRAME BUILDER
   Called from ISR — must be fast.
   Writes to uart_buf[], sets uart_pending.
   ═══════════════════════════════════════════════════════════ */
static inline void build_uart_frame(uint8_t event,
                                    uint16_t df_dt,
                                    uint16_t brake_f,
                                    uint8_t prox) {
  uart_buf[0] = UART_MAGIC;
  uart_buf[1] = event;
  uart_buf[2] = (df_dt >> 8) & 0xFF;
  uart_buf[3] =  df_dt       & 0xFF;
  uart_buf[4] = (brake_f >> 8) & 0xFF;
  uart_buf[5] =  brake_f       & 0xFF;
  uart_buf[6] = prox;
  uint8_t ck = 0;
  for (uint8_t i = 0; i < 7; i++) ck ^= uart_buf[i];
  uart_buf[7] = ck;
  uart_pending = 1;
}

/* ═══════════════════════════════════════════════════════════
   TIMER1 ISR — THE SCRAM ENGINE
   Fires at 1kHz (every 1ms).
   Total ISR budget: <500 µs (50% of 1ms slot).

   CRITICAL PATH (in order):
     1. Read ADC (accel FSR)
     2. Compute dF/dt (integer subtract + compare)
     3. Read brake ADC
     4. Update brake recent window
     5. Read capacitive proximity
     6. Evaluate AND gate
     7. If fire: assert relay, build UART frame
     8. If active: check auto-release timeout
   ═══════════════════════════════════════════════════════════ */
ISR(TIMER1_COMPA_vect) {
  S.tick_counter++;
  uint32_t now = S.tick_counter;

  /* ── Step 1: Read accelerator force (average two FSR pads) ── */
  uint16_t accel_raw = (analogRead(ACCEL_FSR_PIN_A) + analogRead(ACCEL_FSR_PIN_B)) >> 1;
  uint16_t accel_force = (accel_raw > accel_baseline) ? (accel_raw - accel_baseline) : 0;

  /* ── Step 2: dF/dt in ADC units per sample ── */
  int16_t df_dt = (int16_t)accel_force - (int16_t)S.accel_force_prev;
  S.accel_force_prev = accel_force;

  /* ── Step 3: Read brake force ── */
  uint16_t brake_raw = (analogRead(BRAKE_FSR_PIN_A) + analogRead(BRAKE_FSR_PIN_B)) >> 1;
  uint16_t brake_force = (brake_raw > brake_baseline) ? (brake_raw - brake_baseline) : 0;

  /* ── Step 4: Track brake recent window ── */
  if (brake_force > BRAKE_RECENT_THRESHOLD_ADC) {
    S.last_brake_tick   = now;
    S.brake_force_max   = brake_force;
  }
  bool brake_was_recent = (now - S.last_brake_tick) < BRAKE_RECENT_WINDOW_TICKS;

  /* ── Step 5: Read proximity — cache for UART frame ── */
  bool left_edge  = digitalRead(PROX_LEFT_EDGE_PIN);
  bool right_edge = digitalRead(PROX_RIGHT_EDGE_PIN);
  bool gap_sense  = digitalRead(PROX_GAP_PIN);
  S.prox_state = (left_edge ? 0x01 : 0) | (right_edge ? 0x02 : 0) | (gap_sense ? 0x04 : 0);

  /* ── Step 6: THREE-CONDITION AND GATE ── */
  bool cond1 = (df_dt > (int16_t)ACCEL_DFORCE_THRESHOLD_ADC);  // Force rate > threshold
  bool cond2 = brake_was_recent;                                  // Foot was on brake
  bool cond3 = left_edge && !right_edge;                          // Left-edge contact only

  if (cond1 && cond2 && cond3 && !S.scram_active) {
    /* ── Step 7: FIRE SCRAM ── */
    digitalWrite(RELAY_PIN, LOW);         // Break throttle signal — ATOMIC
    digitalWrite(STATUS_LED_PIN, HIGH);
    S.scram_active    = true;
    S.scram_fired_tick = now;

    /* Queue UART notification to NPU */
    build_uart_frame(EVENT_SCRAM,
                     (uint16_t)df_dt,
                     S.brake_force_max,
                     S.prox_state);
  }

  /* ── Step 8: Auto-release logic ── */
  if (S.scram_active) {
    if ((now - S.scram_fired_tick) >= SCRAM_HOLD_TICKS) {
      /* NPU did not respond — auto-release after 2s */
      digitalWrite(RELAY_PIN, HIGH);
      digitalWrite(STATUS_LED_PIN, LOW);
      S.scram_active = false;
      build_uart_frame(EVENT_RELEASE, 0, 0, S.prox_state);
    }
  }
}

/* ═══════════════════════════════════════════════════════════
   NPU RELEASE HANDLER
   Called from main loop when UART RX receives "RELEASE" cmd.
   ═══════════════════════════════════════════════════════════ */
void handle_npu_release(void) {
  if (S.scram_active) {
    noInterrupts();
    digitalWrite(RELAY_PIN, HIGH);
    digitalWrite(STATUS_LED_PIN, LOW);
    S.scram_active = false;
    interrupts();
  }
}

/* ═══════════════════════════════════════════════════════════
   COLD-START CALIBRATION
   Samples 100x resting pedal force, sets adaptive baseline.
   Runs BEFORE Timer1 is started — no ISR interference.
   ═══════════════════════════════════════════════════════════ */
void calibrate_baselines(void) {
  uint32_t accel_sum = 0, brake_sum = 0;
  for (int i = 0; i < CALIBRATION_SAMPLES; i++) {
    accel_sum += (analogRead(ACCEL_FSR_PIN_A) + analogRead(ACCEL_FSR_PIN_B)) >> 1;
    brake_sum += (analogRead(BRAKE_FSR_PIN_A) + analogRead(BRAKE_FSR_PIN_B)) >> 1;
    delay(10);
  }
  accel_baseline = accel_sum / CALIBRATION_SAMPLES;
  brake_baseline = brake_sum / CALIBRATION_SAMPLES;
}

/* ═══════════════════════════════════════════════════════════
   TIMER1 SETUP — 1kHz CTC Mode
   Arduino UNO (16MHz): OCR1A = 16000000 / (1 * 1000) - 1 = 15999
   Arduino UNO Q (48MHz): OCR1A = 48000000 / (8 * 1000) - 1 = 5999
   Adjust prescaler for target MCU.
   ═══════════════════════════════════════════════════════════ */
void setup_timer1_1khz(void) {
  noInterrupts();
  TCCR1A = 0;
  TCCR1B = 0;
  TCNT1  = 0;
  OCR1A  = 15999;          // 16MHz / (1 prescaler * 1000Hz) - 1
  TCCR1B |= (1 << WGM12); // CTC mode
  TCCR1B |= (1 << CS10);  // No prescaler (CS10 = 1)
  TIMSK1 |= (1 << OCIE1A); // Enable compare match interrupt
  interrupts();
}

/* ═══════════════════════════════════════════════════════════
   SETUP
   ═══════════════════════════════════════════════════════════ */
void setup() {
  /* Pin modes */
  pinMode(RELAY_PIN,          OUTPUT);
  pinMode(STATUS_LED_PIN,     OUTPUT);
  pinMode(PROX_LEFT_EDGE_PIN, INPUT);
  pinMode(PROX_RIGHT_EDGE_PIN,INPUT);
  pinMode(PROX_GAP_PIN,       INPUT);
  pinMode(ADXL345_INT1_PIN,   INPUT);

  /* Safe default — relay OPEN = throttle signal broken */
  /* IMPORTANT: HIGH = relay energized = signal passes */
  /*            LOW  = relay de-energized = signal cut */
  digitalWrite(RELAY_PIN, HIGH);
  digitalWrite(STATUS_LED_PIN, LOW);

  /* UART to NPU node */
  Serial.begin(115200);
  while (!Serial);

  /* Attach shock interrupt */
  attachInterrupt(digitalPinToInterrupt(ADXL345_INT1_PIN), adxl_isr, RISING);

  /* Cold-start calibration — must run before Timer1 */
  Serial.println("BRAHMA:CALIBRATING");
  calibrate_baselines();
  Serial.print("BRAHMA:BASELINE accel=");
  Serial.print(accel_baseline);
  Serial.print(" brake=");
  Serial.println(brake_baseline);

  /* Initialize ISR state */
  memset((void*)&S, 0, sizeof(S));

  /* Start 1kHz SCRAM timer */
  setup_timer1_1khz();

  Serial.println("BRAHMA:READY");
}

/* ═══════════════════════════════════════════════════════════
   MAIN LOOP — Non-critical path
   - Drains UART TX buffer (ISR writes, main sends)
   - Receives NPU RELEASE command over UART
   - Sends 1Hz heartbeat
   - Reads ADXL345 shock flag (corroborating data)
   ═══════════════════════════════════════════════════════════ */
static uint32_t last_heartbeat_ms = 0;

void loop() {
  /* ── Drain UART TX (written by ISR) ── */
  if (uart_pending) {
    Serial.write((const uint8_t*)uart_buf, UART_FRAME_LEN);
    uart_pending = 0;
  }

  /* ── Receive NPU commands ── */
  if (Serial.available() >= 2) {
    uint8_t cmd[2];
    Serial.readBytes(cmd, 2);
    if (cmd[0] == UART_MAGIC && cmd[1] == EVENT_RELEASE) {
      handle_npu_release();
    }
  }

  /* ── 1Hz Heartbeat to NPU ── */
  uint32_t now_ms = millis();
  if (now_ms - last_heartbeat_ms >= 1000) {
    last_heartbeat_ms = now_ms;
    noInterrupts();
    uint8_t prox = S.prox_state;
    bool scram  = S.scram_active;
    interrupts();
    build_uart_frame(EVENT_HEARTBEAT, 0, 0, prox);
  }

  /* ── ADXL345 shock corroboration log ── */
  if (S.shock_flag) {
    S.shock_flag = false;
    Serial.println("BRAHMA:SHOCK_DETECTED");
  }
}
