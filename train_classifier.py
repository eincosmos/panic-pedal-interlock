"""
BRAHMA — Panic Classifier Training Script
Trains a 3-layer MLP on synthetic + labeled pedal force data.
Exports to ONNX (INT8 quantized for Hexagon NPU).

FEATURE SPACE:
  [0] dF_dt_norm       — normalized accelerator force rate (0–1)
  [1] brake_force_norm — normalized brake force (0–1)
  [2] left_edge_bit    — capacitive left-edge contact (0/1)
  [3] right_edge_bit   — capacitive right-edge contact (0/1)
  [4] gap_bit          — capacitive gap sensor (0/1)

LABELS:
  0 = Normal driving (evasive stomp, launch control, etc.)
  1 = Panic misapplication

SYNTHETIC DATASET GENERATION:
  Panic events: high dF_dt + brake_recent + left_edge=True + right_edge=False
  Normal events: high dF_dt + NO brake_recent + center contact (right=True, left=False)
  Track events: low dF_dt, heel-toe (both edges active)

Run: python train_classifier.py
Outputs: models/brahma_panic_classifier.onnx
"""

import numpy as np
from pathlib import Path

try:
    import torch
    import torch.nn as nn
    import torch.optim as optim
    from torch.utils.data import DataLoader, TensorDataset
    TORCH_AVAILABLE = True
except ImportError:
    TORCH_AVAILABLE = False
    print("WARNING: PyTorch not installed — generating placeholder ONNX only")

# ─────────────────────────────────────────────
# SYNTHETIC DATA GENERATION
# Models the BRAHMA AND gate conditions with noise
# ─────────────────────────────────────────────
def generate_synthetic_dataset(n_samples: int = 10000, seed: int = 42) -> tuple:
    rng = np.random.default_rng(seed)
    X = np.zeros((n_samples, 5), dtype=np.float32)
    y = np.zeros(n_samples, dtype=np.int64)

    for i in range(n_samples):
        event_type = rng.integers(0, 4)  # 0=panic, 1=evasive, 2=launch, 3=heeltoe

        if event_type == 0:  # PANIC MISAPPLICATION
            df_dt       = rng.uniform(0.75, 1.0)    # High force rate
            brake_f     = rng.uniform(0.3, 0.9)     # Brake was pressed
            left_edge   = 1.0 if rng.random() > 0.05 else 0.0   # 95% left edge
            right_edge  = 1.0 if rng.random() < 0.05 else 0.0   # 5% right (noise)
            gap         = 1.0 if rng.random() > 0.3 else 0.0
            y[i] = 1

        elif event_type == 1:  # EVASIVE STOMP (intentional)
            df_dt       = rng.uniform(0.7, 1.0)     # Also high force rate
            brake_f     = rng.uniform(0.0, 0.15)    # Brake not recently held
            left_edge   = 1.0 if rng.random() < 0.1 else 0.0   # Rare left-edge
            right_edge  = 1.0 if rng.random() > 0.2 else 0.0   # Center contact
            gap         = 0.0
            y[i] = 0

        elif event_type == 2:  # LAUNCH CONTROL
            df_dt       = rng.uniform(0.6, 1.0)     # High force
            brake_f     = rng.uniform(0.0, 0.05)    # No brake
            left_edge   = 0.0
            right_edge  = 1.0 if rng.random() > 0.3 else 0.0
            gap         = 0.0
            y[i] = 0

        else:  # HEEL-TOE
            df_dt       = rng.uniform(0.2, 0.6)     # Moderate force
            brake_f     = rng.uniform(0.4, 0.9)     # Brake held simultaneously
            left_edge   = 1.0 if rng.random() > 0.5 else 0.0
            right_edge  = 1.0 if rng.random() > 0.3 else 0.0
            gap         = 1.0
            y[i] = 0

        # Add sensor noise
        noise = rng.normal(0, 0.02, 5)
        X[i] = np.clip([df_dt, brake_f, left_edge, right_edge, gap] + noise, 0, 1)

    return X, y


# ─────────────────────────────────────────────
# MODEL ARCHITECTURE
# 3-layer MLP: 5 → 32 → 16 → 2
# INT8 quantization target: <5KB model size
# ─────────────────────────────────────────────
class PanicMLP(nn.Module):
    def __init__(self):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(5, 32),
            nn.ReLU(),
            nn.Dropout(0.2),
            nn.Linear(32, 16),
            nn.ReLU(),
            nn.Linear(16, 2)
        )

    def forward(self, x):
        logits = self.net(x)
        return torch.softmax(logits, dim=1)


def train_model(X, y, epochs=50, batch_size=256):
    print(f"[TRAIN] Dataset: {X.shape[0]} samples, "
          f"{y.sum()} panic ({100*y.mean():.1f}%)")

    X_t = torch.from_numpy(X)
    y_t = torch.from_numpy(y)

    # 80/20 split
    n_train = int(0.8 * len(X_t))
    X_train, X_val = X_t[:n_train], X_t[n_train:]
    y_train, y_val = y_t[:n_train], y_t[n_train:]

    train_ds = TensorDataset(X_train, y_train)
    train_dl = DataLoader(train_ds, batch_size=batch_size, shuffle=True)

    model   = PanicMLP()
    # Class-weighted loss — false negatives (missed panic) penalized more
    weights = torch.tensor([1.0, 3.0])   # panic class = 3x weight
    loss_fn = nn.CrossEntropyLoss(weight=weights)
    opt     = optim.Adam(model.parameters(), lr=1e-3)
    sched   = optim.lr_scheduler.StepLR(opt, step_size=20, gamma=0.5)

    for epoch in range(epochs):
        model.train()
        total_loss = 0.0
        for xb, yb in train_dl:
            opt.zero_grad()
            pred = model(xb)
            loss = loss_fn(pred, yb)
            loss.backward()
            opt.step()
            total_loss += loss.item()
        sched.step()

        if (epoch + 1) % 10 == 0:
            model.eval()
            with torch.no_grad():
                val_pred  = model(X_val).argmax(dim=1)
                val_acc   = (val_pred == y_val).float().mean().item()
                # Panic recall — critical metric
                panic_idx = (y_val == 1)
                panic_recall = (val_pred[panic_idx] == 1).float().mean().item() if panic_idx.any() else 0
            print(f"  Epoch {epoch+1:3d}: loss={total_loss/len(train_dl):.4f}  "
                  f"val_acc={val_acc:.3f}  panic_recall={panic_recall:.3f}")

    return model


def export_to_onnx(model, output_path: Path):
    model.eval()
    dummy_input = torch.zeros(1, 5)
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(
        model,
        dummy_input,
        str(output_path),
        input_names=["features"],
        output_names=["panic_probs"],
        dynamic_axes={"features": {0: "batch"}, "panic_probs": {0: "batch"}},
        opset_version=17
    )
    print(f"[EXPORT] ONNX saved to {output_path}")
    return output_path


def quantize_to_int8(onnx_path: Path) -> Path:
    """Post-training static quantization for Hexagon NPU."""
    try:
        from onnxruntime.quantization import quantize_static, QuantFormat, QuantType, CalibrationDataReader

        class SimpleCalib(CalibrationDataReader):
            def __init__(self):
                self.data = iter([
                    {"features": np.random.rand(1, 5).astype(np.float32)}
                    for _ in range(100)
                ])
            def get_next(self):
                try: return next(self.data)
                except StopIteration: return None

        out_path = onnx_path.with_name(onnx_path.stem + "_int8.onnx")
        quantize_static(
            str(onnx_path),
            str(out_path),
            calibration_data_reader=SimpleCalib(),
            quant_format=QuantFormat.QOperator,
            per_channel=False,
            weight_type=QuantType.QInt8,
            activation_type=QuantType.QInt8,
        )
        print(f"[EXPORT] INT8 quantized: {out_path}")
        return out_path
    except ImportError:
        print("[EXPORT] onnxruntime.quantization not available — skipping INT8 quantization")
        return onnx_path


if __name__ == "__main__":
    np.random.seed(42)
    X, y = generate_synthetic_dataset(n_samples=20000)
    print(f"Generated {len(X)} samples")

    if TORCH_AVAILABLE:
        model    = train_model(X, y, epochs=50)
        onnx_p   = export_to_onnx(model, Path("models/brahma_panic_classifier.onnx"))
        int8_p   = quantize_to_int8(onnx_p)
        print(f"\n[DONE] Models ready:")
        print(f"  FP32:  {onnx_p}")
        print(f"  INT8:  {int8_p}")
        print(f"\nCopy INT8 model to NPU node: cp {int8_p} npu_node/models/brahma_panic_classifier.onnx")
    else:
        print("[SKIP] PyTorch not installed. Install with: pip install torch onnx onnxruntime")
        print("       Then re-run: python train_classifier.py")
