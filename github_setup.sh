#!/bin/bash
# BRAHMA — GitHub Submission Setup Script
# Run from the BRAHMA/ root directory

set -e

echo "=== BRAHMA GitHub Setup ==="
echo ""

# Init repo
git init
git checkout -b main

# Create .gitignore
cat > .gitignore << 'EOF'
# Python
__pycache__/
*.py[cod]
*.egg-info/
dist/
build/
.venv/
venv/
*.egg

# Models (large files — use Git LFS or upload separately)
npu_node/models/*.onnx

# Runtime data
brahma_events_*.json
brahma_fleet.db
retrain_data_*.json

# Node
node_modules/
.expo/

# IDE
.vscode/
.idea/
*.DS_Store

# Arduino build artifacts
firmware/**/*.hex
firmware/**/*.elf
firmware/**/build/
EOF

# Create models placeholder
mkdir -p npu_node/models
echo "# Place trained ONNX models here. Run: cd npu_node && python train_classifier.py" \
     > npu_node/models/README.md

# Add all files
git add .
git commit -m "feat: BRAHMA v2.0 — Panic Pedal Interlock System

Four-node architecture:
- Node 1: Bare-metal ISR SCRAM controller (Arduino UNO Q)
  - 1kHz Timer1 ISR with three-condition AND gate
  - <50ms relay trigger on dF/dt + brake_recency + edge_contact
  - G3MB-202P SSR throttle signal interlock
  
- Node 2: Copilot+ PC NPU classifier
  - QNN/ONNX INT8 MLP on Qualcomm Hexagon NPU
  - <15ms inference → RELEASE or CONFIRM over UART
  - WebSocket server for mobile node
  
- Node 3: Android mobile alert
  - React Native real-time SCRAM overlay
  - 5-second manual override with confirmation
  
- Node 4: Cloud fleet aggregator
  - FastAPI fleet event storage
  - Panic hotspot heatmap endpoint
  - OTA model retraining trigger

Temporal safety budget: <50ms SCRAM, <70ms NPU round-trip
Inspired by nuclear reactor SCRAM pattern."

echo ""
echo "=== Local repo ready. Push to GitHub: ==="
echo ""
echo "  gh repo create brahma-scram --public --source=. --push"
echo ""
echo "  OR:"
echo ""
echo "  git remote add origin https://github.com/YOUR_USERNAME/brahma-scram.git"
echo "  git push -u origin main"
echo ""
echo "=== Submission checklist ==="
echo "  [ ] Train model: cd npu_node && python train_classifier.py"
echo "  [ ] Flash firmware/scram_controller/brahma_scram.ino to Arduino UNO Q"
echo "  [ ] Flash firmware/pwm_simulator/throttle_simulator.ino to Arduino Uno"
echo "  [ ] Set UART_PORT in npu_node/brahma_npu_node.py"
echo "  [ ] Set NPU_WS_HOST in mobile_node/App.jsx"
echo "  [ ] Wire per hardware/wiring_guide.md"
echo "  [ ] Run calibration: power on UNO Q, wait for BRAHMA:READY"
echo "  [ ] Demo: press brake, then slam accelerator left edge → watch oscilloscope"
