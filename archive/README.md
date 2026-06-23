# Archive

This directory contains superseded files that are retained for historical reference.
**Do not execute anything in this directory.**

## orchestrator.legacy.py

The original standalone pipeline script from before the advanced ingestion
infrastructure was built.

**Why it was replaced:**

| Capability | `orchestrator.legacy.py` | `src/orchestrator/orchestrator.py` |
|---|---|---|
| Firestore `activity_log` event emission | ✗ — absent | ✓ — 12 event types |
| Structured JSON logging (structlog) | ✗ — stdlib `logging.basicConfig` | ✓ |
| Prometheus metrics | ✗ | ✓ |
| Retry policy + dead-letter queue | ✗ | ✓ |
| ML duplicate predictor | ✗ | ✓ |
| Alert scheduler | ✗ | ✓ |
| Adaptive resource-allocation delay | ✗ | ✓ |

The production entry point is and always was:

```bash
python -m src.orchestrator.orchestrator
```

This is the command used by `deploy/zedmora-pipeline.service`.
