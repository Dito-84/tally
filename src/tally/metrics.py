"""CloudWatch Embedded Metric Format: metrics via a structured log line, no API calls."""

from __future__ import annotations

import json
import sys
import time

NAMESPACE = "Tally"
SERVICE = "tally"


def emit(metrics: dict[str, float], stream=None) -> None:
    doc = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": NAMESPACE,
                    "Dimensions": [["Service"]],
                    "Metrics": [{"Name": name, "Unit": "Count"} for name in metrics],
                }
            ],
        },
        "Service": SERVICE,
        **metrics,
    }
    print(json.dumps(doc), file=stream or sys.stdout, flush=True)
