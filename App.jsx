/**
 * BRAHMA Mobile Node — React Native (Android)
 * 
 * Connects to NPU node WebSocket.
 * Displays SCRAM alert with panic probability.
 * Allows 5-second manual override (driver confirms intent).
 * 
 * WebSocket message schema (from NPU node):
 * {
 *   "timestamp": "2025-...",
 *   "df_dt_raw": 234,
 *   "brake_force": 89,
 *   "prox_flags": 1,
 *   "left_edge": true,
 *   "right_edge": false,
 *   "gap": false,
 *   "npu_decision": "CONFIRM",
 *   "npu_prob": 0.94,
 *   "latency_ms": 12.3
 * }
 */

import React, { useState, useEffect, useRef, useCallback } from 'react';
import {
  View, Text, TouchableOpacity, StyleSheet,
  Animated, Vibration, Alert, StatusBar, ScrollView
} from 'react-native';

// ─────────────────────────────────────────────
// CONFIG — update NPU_HOST to your PC's IP
// ─────────────────────────────────────────────
const NPU_WS_HOST = '192.168.1.100';   // Copilot+ PC IP on local WiFi
const NPU_WS_PORT = 8765;
const NPU_WS_URL  = `ws://${NPU_WS_HOST}:${NPU_WS_PORT}`;

const OVERRIDE_COUNTDOWN_S = 5;       // 5-second manual override window
const VIBRATION_PATTERN    = [0, 300, 100, 300, 100, 300]; // SOS-like

// ─────────────────────────────────────────────
// TYPES
// ─────────────────────────────────────────────
const EVENT_TYPES = { SCRAM: 'SCRAM', RELEASE: 'RELEASE', HEARTBEAT: 'HEARTBEAT' };

// ─────────────────────────────────────────────
// SCRAM ALERT OVERLAY
// Full-screen red overlay with probability display
// ─────────────────────────────────────────────
function ScramAlert({ event, onOverride, overrideSecondsLeft }) {
  const pulseAnim = useRef(new Animated.Value(1)).current;

  useEffect(() => {
    const pulse = Animated.loop(
      Animated.sequence([
        Animated.timing(pulseAnim, { toValue: 1.1, duration: 300, useNativeDriver: true }),
        Animated.timing(pulseAnim, { toValue: 1.0, duration: 300, useNativeDriver: true }),
      ])
    );
    pulse.start();
    return () => pulse.stop();
  }, []);

  const decisionColor = {
    'CONFIRM':   '#FF0000',
    'RELEASE':   '#00FF00',
    'UNCERTAIN': '#FFA500',
    'PENDING':   '#FFFF00',
  }[event?.npu_decision] ?? '#FF0000';

  return (
    <Animated.View style={[styles.scram_overlay, { transform: [{ scale: pulseAnim }] }]}>
      <StatusBar backgroundColor="#FF0000" barStyle="light-content" />

      <Text style={styles.scram_header}>⚠ BRAHMA SCRAM ACTIVE</Text>
      <Text style={styles.scram_sub}>THROTTLE SIGNAL INTERCEPTED</Text>

      <View style={styles.scram_data_box}>
        <Text style={styles.scram_data_label}>NPU DECISION</Text>
        <Text style={[styles.scram_decision, { color: decisionColor }]}>
          {event?.npu_decision ?? '—'}
        </Text>

        <Text style={styles.scram_data_label}>PANIC PROBABILITY</Text>
        <Text style={styles.scram_prob}>
          {event?.npu_prob != null ? `${(event.npu_prob * 100).toFixed(1)}%` : '—'}
        </Text>

        <Text style={styles.scram_data_label}>NPU LATENCY</Text>
        <Text style={styles.scram_latency}>
          {event?.latency_ms != null ? `${event.latency_ms.toFixed(1)}ms` : '—'}
        </Text>
      </View>

      <View style={styles.sensor_row}>
        <SensorPill label="dF/dt" value={event?.df_dt_raw} />
        <SensorPill label="Brake" value={event?.brake_force} />
        <SensorPill label="L-Edge" value={event?.left_edge ? '✓' : '✗'} active={event?.left_edge} />
        <SensorPill label="R-Edge" value={event?.right_edge ? '✓' : '✗'} active={event?.right_edge} />
      </View>

      <TouchableOpacity style={styles.override_btn} onPress={onOverride}>
        <Text style={styles.override_btn_text}>
          MANUAL OVERRIDE ({overrideSecondsLeft}s)
        </Text>
      </TouchableOpacity>
      <Text style={styles.override_warning}>
        Only press if throttle cut was a false alarm
      </Text>
    </Animated.View>
  );
}

function SensorPill({ label, value, active }) {
  return (
    <View style={[styles.pill, active === false && styles.pill_inactive]}>
      <Text style={styles.pill_label}>{label}</Text>
      <Text style={styles.pill_value}>{value ?? '—'}</Text>
    </View>
  );
}

// ─────────────────────────────────────────────
// EVENT LOG ROW
// ─────────────────────────────────────────────
function EventRow({ event, index }) {
  const bg = event.npu_decision === 'CONFIRM' ? '#330000'
           : event.npu_decision === 'RELEASE' ? '#003300'
           : '#111111';
  return (
    <View style={[styles.event_row, { backgroundColor: bg }]}>
      <Text style={styles.event_ts}>{new Date(event.timestamp).toLocaleTimeString()}</Text>
      <Text style={styles.event_decision}>{event.npu_decision}</Text>
      <Text style={styles.event_prob}>{(event.npu_prob * 100).toFixed(0)}%</Text>
      <Text style={styles.event_latency}>{event.latency_ms?.toFixed(1)}ms</Text>
    </View>
  );
}

// ─────────────────────────────────────────────
// MAIN APP
// ─────────────────────────────────────────────
export default function BrahmaApp() {
  const [wsStatus,      setWsStatus]      = useState('DISCONNECTED');
  const [scram_active,  setScramActive]   = useState(false);
  const [current_event, setCurrentEvent]  = useState(null);
  const [event_log,     setEventLog]      = useState([]);
  const [override_secs, setOverrideSecs]  = useState(OVERRIDE_COUNTDOWN_S);
  const [heartbeat_ts,  setHeartbeatTs]   = useState(null);

  const ws_ref          = useRef(null);
  const override_timer  = useRef(null);

  /* ── WebSocket connect / reconnect ── */
  const connect = useCallback(() => {
    if (ws_ref.current?.readyState === WebSocket.OPEN) return;
    const ws = new WebSocket(NPU_WS_URL);

    ws.onopen = () => {
      setWsStatus('CONNECTED');
      console.log('[WS] Connected to NPU node');
    };

    ws.onclose = () => {
      setWsStatus('DISCONNECTED');
      console.log('[WS] Disconnected — reconnecting in 3s');
      setTimeout(connect, 3000);
    };

    ws.onerror = (e) => {
      console.error('[WS] Error', e.message);
    };

    ws.onmessage = (msg) => {
      try {
        const event = JSON.parse(msg.data);
        handleEvent(event);
      } catch (e) {
        console.error('[WS] Parse error', e);
      }
    };

    ws_ref.current = ws;
  }, []);

  useEffect(() => {
    connect();
    return () => ws_ref.current?.close();
  }, [connect]);

  /* ── Event handler ── */
  const handleEvent = useCallback((event) => {
    if (event.npu_decision === 'HEARTBEAT' || !event.npu_decision) {
      setHeartbeatTs(new Date().toLocaleTimeString());
      return;
    }

    setCurrentEvent(event);
    setEventLog(prev => [event, ...prev].slice(0, 50));  // Keep last 50

    if (event.npu_decision === 'CONFIRM' || event.npu_decision === 'UNCERTAIN') {
      setScramActive(true);
      setOverrideSecs(OVERRIDE_COUNTDOWN_S);
      Vibration.vibrate(VIBRATION_PATTERN);

      // Start override countdown
      clearInterval(override_timer.current);
      let secs = OVERRIDE_COUNTDOWN_S;
      override_timer.current = setInterval(() => {
        secs -= 1;
        setOverrideSecs(secs);
        if (secs <= 0) {
          clearInterval(override_timer.current);
          // Override window expired — SCRAM stands
        }
      }, 1000);

    } else if (event.npu_decision === 'RELEASE') {
      setScramActive(false);
      clearInterval(override_timer.current);
      Vibration.cancel();
    }
  }, []);

  /* ── Manual override ── */
  const handleOverride = useCallback(() => {
    Alert.alert(
      'Confirm Manual Override',
      'This will release the throttle interlock. Only confirm if this was a false alarm.',
      [
        { text: 'Cancel', style: 'cancel' },
        {
          text: 'RELEASE INTERLOCK',
          style: 'destructive',
          onPress: () => {
            setScramActive(false);
            clearInterval(override_timer.current);
            Vibration.cancel();
            console.log('[OVERRIDE] Manual release issued');
            // In production: send BLE command back to SCRAM controller
          }
        }
      ]
    );
  }, []);

  /* ── STATUS SCREEN ── */
  return (
    <View style={styles.root}>
      {scram_active && current_event ? (
        <ScramAlert
          event={current_event}
          onOverride={handleOverride}
          overrideSecondsLeft={override_secs}
        />
      ) : (
        <View style={styles.status_screen}>
          <Text style={styles.brahma_title}>BRAHMA</Text>
          <Text style={styles.brahma_sub}>Panic Pedal Interlock</Text>

          <View style={[
            styles.ws_status_badge,
            { backgroundColor: wsStatus === 'CONNECTED' ? '#003300' : '#330000' }
          ]}>
            <Text style={styles.ws_status_text}>
              {wsStatus === 'CONNECTED' ? '● LIVE' : '○ CONNECTING...'}
            </Text>
          </View>

          {heartbeat_ts && (
            <Text style={styles.heartbeat}>Last heartbeat: {heartbeat_ts}</Text>
          )}

          <Text style={styles.log_header}>EVENT LOG</Text>
          <View style={styles.log_headers_row}>
            <Text style={[styles.event_ts, styles.col_header]}>TIME</Text>
            <Text style={[styles.event_decision, styles.col_header]}>DECISION</Text>
            <Text style={[styles.event_prob, styles.col_header]}>PROB</Text>
            <Text style={[styles.event_latency, styles.col_header]}>LAT</Text>
          </View>
          <ScrollView style={styles.log_scroll}>
            {event_log.length === 0 ? (
              <Text style={styles.no_events}>No events yet. System monitoring pedal cluster.</Text>
            ) : (
              event_log.map((ev, i) => <EventRow key={i} event={ev} index={i} />)
            )}
          </ScrollView>
        </View>
      )}
    </View>
  );
}

// ─────────────────────────────────────────────
// STYLES
// ─────────────────────────────────────────────
const styles = StyleSheet.create({
  root:              { flex: 1, backgroundColor: '#000' },

  /* SCRAM OVERLAY */
  scram_overlay:     { flex: 1, backgroundColor: '#1A0000', alignItems: 'center',
                       justifyContent: 'center', padding: 24 },
  scram_header:      { fontSize: 28, fontWeight: '900', color: '#FF3333',
                       letterSpacing: 2, textAlign: 'center' },
  scram_sub:         { fontSize: 14, color: '#FF9999', marginTop: 4, textAlign: 'center' },
  scram_data_box:    { marginTop: 24, width: '100%', backgroundColor: '#2A0000',
                       borderRadius: 12, padding: 16, alignItems: 'center' },
  scram_data_label:  { fontSize: 11, color: '#888', letterSpacing: 1, marginTop: 12 },
  scram_decision:    { fontSize: 36, fontWeight: '900', letterSpacing: 3 },
  scram_prob:        { fontSize: 48, fontWeight: '900', color: '#FF3333' },
  scram_latency:     { fontSize: 16, color: '#FF9999' },
  sensor_row:        { flexDirection: 'row', marginTop: 20, gap: 8 },
  pill:              { backgroundColor: '#2A0000', borderRadius: 8, padding: 8,
                       alignItems: 'center', minWidth: 70 },
  pill_inactive:     { opacity: 0.4 },
  pill_label:        { fontSize: 10, color: '#888', letterSpacing: 0.5 },
  pill_value:        { fontSize: 16, color: '#FF6666', fontWeight: '700' },
  override_btn:      { marginTop: 32, backgroundColor: '#FF3333', borderRadius: 12,
                       paddingHorizontal: 32, paddingVertical: 16 },
  override_btn_text: { fontSize: 16, fontWeight: '900', color: '#FFF', letterSpacing: 1 },
  override_warning:  { fontSize: 11, color: '#888', marginTop: 8, textAlign: 'center' },

  /* STATUS SCREEN */
  status_screen:     { flex: 1, padding: 24 },
  brahma_title:      { fontSize: 32, fontWeight: '900', color: '#FFF', letterSpacing: 4,
                       marginTop: 48, textAlign: 'center' },
  brahma_sub:        { fontSize: 12, color: '#666', letterSpacing: 2, textAlign: 'center',
                       marginBottom: 24 },
  ws_status_badge:   { borderRadius: 8, paddingHorizontal: 16, paddingVertical: 8,
                       alignSelf: 'center', marginBottom: 8 },
  ws_status_text:    { fontSize: 14, fontWeight: '700', color: '#FFF' },
  heartbeat:         { fontSize: 11, color: '#444', textAlign: 'center', marginBottom: 24 },
  log_header:        { fontSize: 11, color: '#666', letterSpacing: 2, marginBottom: 8 },
  log_headers_row:   { flexDirection: 'row', paddingBottom: 4,
                       borderBottomWidth: 1, borderBottomColor: '#222' },
  col_header:        { color: '#555', fontSize: 10, fontWeight: '700' },
  log_scroll:        { flex: 1 },
  no_events:         { color: '#444', fontSize: 13, marginTop: 24, textAlign: 'center' },

  /* EVENT ROW */
  event_row:         { flexDirection: 'row', padding: 8, borderRadius: 4,
                       marginBottom: 2, alignItems: 'center' },
  event_ts:          { flex: 2, fontSize: 11, color: '#888' },
  event_decision:    { flex: 2, fontSize: 11, color: '#FFF', fontWeight: '700' },
  event_prob:        { flex: 1, fontSize: 11, color: '#CCC', textAlign: 'right' },
  event_latency:     { flex: 1, fontSize: 10, color: '#666', textAlign: 'right' },
});
