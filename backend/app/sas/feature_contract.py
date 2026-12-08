"""Sepsis features in the deployed ONNX column order."""

SEPSIS_FEATURES = ("spo2", "systolic_bp", "temperature", "wbc")
SEPSIS_TASK = "sepsis_early_warning"
P1_FALLBACK = 0.026
P0_FALLBACK = 0.974
