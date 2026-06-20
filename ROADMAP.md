# Zedmora Video Orchestration Pipeline — Enhancement Roadmap

## Executive Summary

This roadmap outlines a phased approach to evolve the Zedmora orchestrator from a stateless CLI tool into a fully-featured enterprise platform with real-time monitoring, analytics, and operational intelligence.

**Target Timeline:** Q3 2025 — Q1 2026  
**Overall Objective:** Reduce operational overhead by 80% through automation, observability, and intelligent alerting.

---

## Phase 1: Observability & Reliability Foundation (Q3 2025)

### Goal
Instrument the existing orchestrator with structured logging, metrics collection, and a fault-tolerant retry mechanism.

### Deliverables

#### 1.1 Structured Logging System
- **What:** Replace unstructured log lines with JSON-structured logs (JSON Lines format)
- **Outputs:**
  - Timestamp, log level, operation ID, video ID, stage (scrape/upload/catalog), duration, status
  - Structured error context: error type, stack trace, remediation hint
- **Storage:** CloudLogging (GCP) or equivalent; queryable by video_id, status, error_type
- **Constraints:**
  - Zero latency impact on orchestrator (async logging via queue)
  - Retention: 90 days for all logs, 1 year for error logs
- **Implementation:**
  - Add `structlog` library to `requirements.txt`
  - Create `logger.py` module with custom JSON formatter
  - Update all log statements in `orchestrator.py` to use structured fields
  - **Effort:** 16 hours

#### 1.2 Metrics Collection
- **What:** Export operational metrics to Prometheus/StackDriver
- **Metrics:**
  - Videos scraped per channel (gauge)
  - Videos uploaded (counter, tagged by strategy: direct-URL vs. local)
  - Videos blocked/failed (counter, tagged by error type)
  - Upload duration percentiles (p50, p95, p99)
  - Firestore read/write latency
- **Constraints:**
  - Metrics push interval: 60 seconds
  - No PII in metric labels
- **Implementation:**
  - Add `prometheus-client` library
  - Create `metrics.py` module with gauge/counter definitions
  - Emit metrics at key checkpoints (post-scrape, post-upload, post-catalog)
  - **Effort:** 12 hours

#### 1.3 Intelligent Retry Mechanism
- **What:** Add exponential backoff with jitter for transient failures
- **Behavior:**
  - BLOCKED videos: no retry (log for manual review)
  - FAILED videos: retry up to 3 times with exponential backoff (2s, 4s, 8s)
  - Permanent failures: move to dead-letter queue after 3 retries
- **Dead-Letter Storage:** Firestore collection `failed_videos` for manual intervention
- **Constraints:**
  - Retry logic must not exceed 30s per video
  - Rate-limiting remains at `INTER_VIDEO_DELAY` between attempts
- **Implementation:**
  - Add `tenacity` library for retry decorators
  - Create `retry_policy.py` with backoff strategies
  - Integrate into `process_video()` and `upload_video()` functions
  - **Effort:** 8 hours

#### 1.4 Health Check Endpoint
- **What:** Add a `/health` HTTP endpoint for orchestrator status
- **Response:**
  - Status: healthy/degraded/unhealthy
  - Last successful scrape timestamp per channel
  - Firestore connectivity: OK/FAIL
  - Dailymotion API connectivity: OK/FAIL
- **Constraints:**
  - Response time <500ms
  - No authentication required for public deployments
- **Implementation:**
  - Add `fastapi` or `flask` to requirements.txt
  - Create `health.py` module with health check logic
  - Launch HTTP server on port 8888 (configurable via env var)
  - **Effort:** 6 hours

**Phase 1 Effort Total:** ~42 hours  
**Phase 1 Dependencies:** None  
**Phase 1 Success Criteria:**
- All logs are JSON-structured and queryable
- Metrics exported to Prometheus with 60s push interval
- Transient failures retry 3 times with exponential backoff
- Health endpoint responds within 500ms

---

## Phase 2: Real-Time Monitoring Dashboard (Q4 2025)

### Goal
Provide operators with a single pane of glass to monitor ingestion pipelines in real-time.

### Deliverables

#### 2.1 Web Dashboard UI
- **What:** React-based single-page application (SPA) served from the orchestrator
- **Pages:**
  - **Overview:** Live pipeline status, video throughput (videos/hour), success rate (%), average upload time
  - **Channel Monitor:** Per-channel metrics (videos queued, uploaded today, blocked today), live activity feed
  - **Video Inspector:** Search/filter by video ID, status, error type; drill-down into individual video details
  - **Error Log:** Searchable error log with stacktraces, remediation hints, bulk retry options
- **Real-Time Updates:** WebSocket connection for live status push (Firestore Change Streams or polling fallback)
- **Tech Stack:**
  - Frontend: React 18 + TypeScript
  - State Management: TanStack Query for Firestore subscriptions
  - UI Components: Shadcn/ui (accessible, dark-mode ready)
  - Build: Vite for fast HMR
- **Constraints:**
  - Load time <3s on 3G connection
  - Support 10+ concurrent users without performance degradation
  - Works on desktop and tablet (responsive design)
  - Accessible (WCAG 2.1 AA)
- **Implementation:**
  - Create `frontend/` directory at project root
  - Set up React project with Vite
  - Create reusable components for charts (ApexCharts/Recharts) and data tables
  - Implement Firestore real-time listeners for live updates
  - Build and serve dashboard at `http://localhost:8888/dashboard`
  - **Effort:** 60 hours

#### 2.2 Live Activity Feed
- **What:** Append-only event stream of pipeline activities
- **Events:**
  - `SCRAPE_STARTED`, `SCRAPE_COMPLETED`, `SCRAPE_FAILED`
  - `VIDEO_DISCOVERED`, `VIDEO_SKIPPED`, `VIDEO_PROCESSING`, `VIDEO_UPLOADED`, `VIDEO_BLOCKED`
  - `UPLOAD_VIA_DIRECT_URL`, `UPLOAD_VIA_LOCAL`, `UPLOAD_RETRY`
  - `CATALOG_CARD_WRITTEN`
- **Storage:** Firestore collection `activity_log` (capped at 50k most recent entries)
- **Real-Time Delivery:** Firestore Change Streams to dashboard
- **Constraints:**
  - Event latency <1s from orchestrator to dashboard
  - Event payload <1KB per event
- **Implementation:**
  - Add event emission to orchestrator at key orchestration points
  - Use Firestore `onSnapshot()` in dashboard for real-time subscription
  - Implement pagination/infinite scroll in activity feed UI
  - **Effort:** 20 hours

#### 2.3 Alert Configuration Panel
- **What:** UI to configure and manage operational alerts
- **Alerts:**
  - Error rate exceeds 10% in last 1 hour
  - No videos uploaded in last 2 hours (pipeline stuck)
  - Firestore quota warning (>1000 reads/min)
  - Dailymotion API rate limit approaching
  - Failed video queue exceeds 50 items
- **Actions:** Email, Slack webhook, PagerDuty incident, SMS
- **Persistence:** Alert rules stored in Firestore collection `alert_rules`
- **Constraints:**
  - Alert evaluation every 5 minutes
  - Alert delivery within 5 minutes of trigger
- **Implementation:**
  - Create `alerts.py` module for alert evaluation logic
  - Add scheduler (APScheduler) to run checks every 5 minutes
  - Implement webhook dispatch for notifications
  - Build alert config UI in dashboard
  - **Effort:** 28 hours

**Phase 2 Effort Total:** ~108 hours  
**Phase 2 Dependencies:** Phase 1 (structured logging, metrics, health checks)  
**Phase 2 Success Criteria:**
- Dashboard loads in <3s
- Live activity feed updates within 1s
- 10+ concurrent users supported without lag
- All alert types fire correctly and deliver within 5 minutes

---

## Phase 3: Advanced Analytics & Insights (Q1 2026)

### Goal
Extract actionable business intelligence from pipeline telemetry to optimize operations and identify trends.

### Deliverables

#### 3.1 Analytics Data Warehouse
- **What:** Time-series aggregation of pipeline events into analytics tables
- **Schema:**
  - `analytics_daily`: Per-day rollup (videos_scraped, videos_uploaded, videos_blocked, success_rate, avg_upload_time_ms)
  - `analytics_hourly`: Per-hour rollup (same dimensions) for fine-grained trending
  - `analytics_by_channel`: Per-channel daily metrics (scraped, uploaded, blocked, dedup_rate)
  - `analytics_by_error_type`: Error frequency distribution (copyright, timeout, network, etc.)
- **Storage:** BigQuery (or Firestore collections for simpler deployments)
- **Update Frequency:** Daily rollup at 00:00 UTC; hourly aggregates at :00 of each hour
- **Constraints:**
  - Aggregation latency <5 minutes
  - Data retention: 2 years
  - Cost <$50/month for analytics queries
- **Implementation:**
  - Create `analytics.py` module with daily/hourly aggregation jobs
  - Deploy aggregation as Cloud Scheduled job (GCP) or cron
  - Schema defined in Firestore or BigQuery
  - **Effort:** 32 hours

#### 3.2 Performance Dashboard
- **What:** Executive-facing analytics tab in the web dashboard
- **Visualizations:**
  - **Throughput Trend:** Line chart of videos/day, week-over-week comparison
  - **Success Rate Trend:** Area chart of upload success %, error breakdown (stacked)
  - **Error Distribution:** Pie chart of error types (copyright, timeout, network, storage, etc.)
  - **Channel Performance:** Table of top/bottom performing source channels by success rate
  - **Upload Speed:** Box plot of upload duration by strategy (direct-URL vs. local) and video size bucket
  - **Cost Analysis:** Estimated monthly cloud costs (Firestore reads/writes, storage, bandwidth)
- **Drill-Downs:** Click channel → see daily trend; click error type → filter activity log
- **Exports:** CSV/PDF download of any report
- **Constraints:**
  - Dashboard queries run in <2s
  - Date range selectable (7d, 30d, 90d, YTD, custom)
- **Implementation:**
  - Add analytics queries to backend (`analytics.py`)
  - Extend React dashboard with new Analytics page
  - Integrate ApexCharts for rich visualizations
  - **Effort:** 40 hours

#### 3.3 Anomaly Detection
- **What:** ML-based detection of unusual pipeline behavior
- **Anomalies:**
  - Upload success rate drops >20% from rolling average
  - Upload latency spikes >2x from rolling average
  - Error rate pattern shift (e.g., sudden spike in network errors)
  - Missing expected ingestion from a channel (data quality check)
- **Algorithm:** Isolation Forest (simple, interpretable) or Prophet time-series model (more sophisticated)
- **Alerting:** Anomalies surface in dashboard with confidence score and predicted root cause
- **Constraints:**
  - Model training on first 30 days of data only; update weekly thereafter
  - False positive rate <5%
  - Inference latency <1s
- **Implementation:**
  - Add `scikit-learn` (Isolation Forest) or `prophet` (time-series) to requirements
  - Create `anomaly_detection.py` module
  - Train model on historical analytics data
  - Run anomaly detection job hourly
  - Surface anomalies in dashboard as cards with confidence/explanation
  - **Effort:** 36 hours

#### 3.4 Cost Attribution & Optimization Report
- **What:** Monthly breakdown of cloud resource costs and optimization recommendations
- **Report Contents:**
  - Firestore: read/write costs by collection, hot collections identified
  - Storage: video storage costs (if applicable)
  - Bandwidth: ingress/egress costs, cost per video uploaded
  - Compute: orchestrator runtime hours, cost per video processed
  - Recommendations: "Switch to Realtime Database for activity_log to save $X/month", etc.
- **Delivery:** Email report on 1st of month; dashboard widget with current month YTD cost
- **Constraints:**
  - Report accuracy within 5% of actual GCP billing
  - Recommendations validated by SME before deployment
- **Implementation:**
  - Query GCP Billing API (or Firestore usage metrics)
  - Create `cost_analytics.py` module
  - Build report generation logic with recommendations
  - Schedule report generation on 1st of month
  - **Effort:** 24 hours

**Phase 3 Effort Total:** ~132 hours  
**Phase 3 Dependencies:** Phase 2 (dashboard, structured logging)  
**Phase 3 Success Criteria:**
- Analytics dashboard loads in <2s
- Anomalies detected with >95% true positive rate and <5% false positive rate
- Cost report accuracy within 5% of GCP billing
- Recommendations are actionable and produce measurable savings

---

## Phase 4: Automation & Intelligent Operations (Q2 2026)

### Goal
Reduce manual intervention through automated remediation, intelligent scheduling, and predictive resource provisioning.

### Deliverables

#### 4.1 Scheduled Ingestion & Cron Expression Support
- **What:** Define recurring ingestion jobs with cron syntax
- **Features:**
  - Cron expressions: `0 6 * * *` (daily at 6 AM), `0 */2 * * *` (every 2 hours), etc.
  - Timezone-aware scheduling
  - Per-channel schedules (e.g., channel A daily, channel B weekly)
  - UI to create/edit/pause/resume schedules
- **Storage:** Firestore collection `ingestion_schedules`
- **Execution:** Cloud Scheduler (GCP) or APScheduler
- **Constraints:**
  - Job startup latency <30s
  - No overlapping runs for the same channel (queued if previous run still in progress)
- **Implementation:**
  - Add APScheduler to requirements.txt
  - Create `scheduler.py` module for cron job management
  - Refactor orchestrator into callable task (parameterized by channels)
  - Build schedule management UI in dashboard
  - **Effort:** 28 hours

#### 4.2 Auto-Remediation for Common Failures
- **What:** Automatically retry and resolve common transient failures without human intervention
- **Patterns:**
  - **429 Rate Limit:** Backoff and retry (already in Phase 1, extend here)
  - **Timeout:** Increase timeout threshold by 50%, retry with larger chunk size
  - **Storage Quota:** Alert ops team and pause ingestion until quota increased
  - **Dailymotion OAuth Expired:** Automatically refresh token
  - **Failed Firestore Write:** Batch writes to improve throughput; retry
- **Constraints:**
  - Remediation succeeds 80% of the time
  - Logs all auto-remediation attempts for audit
  - Manual override available (mark video as "manual review")
- **Implementation:**
  - Create `auto_remediation.py` module
  - Extend retry logic with remediation tactics
  - Add observability for remediation success/failure
  - **Effort:** 24 hours

#### 4.3 Dynamic Resource Allocation
- **What:** Automatically scale resource allocation based on predicted load
- **Signals:**
  - Video ingestion rate trends
  - Expected queue depth (based on channel schedules)
  - Historical peak hours
- **Actions:**
  - Adjust `INTER_VIDEO_DELAY` dynamically (faster during off-peak, slower during peak to avoid quota)
  - Spin up additional orchestrator instances (Cloud Run) during predicted peaks
  - Pre-warm connections (Dailymotion, Firestore) before scheduled high-load windows
- **Constraints:**
  - Scaling decisions made 1 hour before predicted load spike
  - Cost increase <10% vs. current static allocation
- **Implementation:**
  - Create `load_predictor.py` with time-series forecast (Prophet or ARIMA)
  - Create `resource_allocator.py` to translate predictions into scaling actions
  - Extend dashboard with resource utilization widget
  - **Effort:** 32 hours

#### 4.4 Webhook Integrations & Event Publishing
- **What:** Publish orchestrator events to external systems
- **Events:** All Phase 2 event types (VIDEO_DISCOVERED, VIDEO_UPLOADED, etc.)
- **Integrations:**
  - Webhook subscriptions (user-defined HTTP endpoints)
  - Cloud Pub/Sub topics (for downstream GCP pipelines)
  - Slack/Discord bot commands (interactive orchestration)
- **Payload:** Structured JSON with event metadata
- **Constraints:**
  - Webhook delivery with 99.9% reliability (retry up to 5 times)
  - Event delivery latency <5s
- **Implementation:**
  - Create `webhooks.py` module for event publishing
  - Add webhook management UI in dashboard
  - Integrate Cloud Pub/Sub SDK
  - **Effort:** 20 hours

#### 4.5 Predictive Deduplication Learning
- **What:** Use historical patterns to predict which videos will be duplicates before upload
- **Approach:**
  - Extract video features: title, description, channel, upload date, duration, hash
  - Train classifier on historical duplicates
  - Pre-score incoming videos (likelihood of being duplicate)
  - Skip high-confidence duplicates without checking Firestore
- **Constraints:**
  - Accuracy >95% on validation set
  - Inference latency <100ms per video
- **Implementation:**
  - Add `xgboost` or similar to requirements.txt
  - Create `dedup_predictor.py` with model training
  - Retrain model monthly on new data
  - Integrate prediction into `process_video()` flow
  - **Effort:** 28 hours

**Phase 4 Effort Total:** ~132 hours  
**Phase 4 Dependencies:** Phase 1 (logging, metrics), Phase 3 (analytics)  
**Phase 4 Success Criteria:**
- Scheduled jobs execute within 30s of cron trigger
- Auto-remediation succeeds 80% of the time for transient failures
- Resource scaling decisions reduce costs by 5-15% vs. static allocation
- Webhook delivery reliability >99.9%
- Predictive deduplication accuracy >95%

---

## Summary Timeline & Effort

| Phase | Focus | Effort | Timeline | Dependencies |
|---|---|---|---|---|
| **1** | Observability & Reliability | 42 hrs | Q3 2025 (4 weeks) | None |
| **2** | Real-Time Dashboard | 108 hrs | Q4 2025 (8 weeks) | Phase 1 |
| **3** | Analytics & Insights | 132 hrs | Q1 2026 (10 weeks) | Phases 1, 2 |
| **4** | Automation & Operations | 132 hrs | Q2 2026 (10 weeks) | Phases 1, 3 |
| **TOTAL** | — | **414 hrs** | **~12 months** | — |

**Estimated Team Capacity:**
- 1 FTE Backend Engineer: 42 hrs (Phase 1)
- 1 FTE Full-Stack Engineer: 108 hrs (Phase 2) + 132 hrs (Phase 3) = 240 hrs
- 1 FTE ML/Analytics Engineer: 132 hrs (Phase 3) + 132 hrs (Phase 4 analytics components) = partial overlap
- **Recommended:** 2 FTE engineers working in parallel (staggered start: Backend → Full-Stack → Analytics)

---

## Risk Mitigation

### Technical Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Firestore costs exceed budget during dashboard spike | High | Implement query caching (Redis), pagination limits, read throttling |
| Real-time WebSocket scalability issue | High | Use Firestore Change Streams (managed), not custom polling; load test with 20+ concurrent users |
| ML anomaly detection false positives flood alerts | Medium | Start with high confidence thresholds (90%+); manual review of alerts first week |
| Scheduling conflicts cause duplicate runs | Medium | Implement distributed lock (Firestore transaction) to prevent concurrent runs |

### Organizational Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Phase delays cascade to dependent phases | High | Modular architecture; Phase 2 dashboard can work without Phase 3 analytics |
| Lack of operational readiness for automation | Medium | Phase 4 pilots auto-remediation on non-critical channels first; full rollout after 2-week burn-in |
| Analytics queries become too expensive | Medium | Implement BigQuery cost controls (slots, maximum bytes billed); monthly cost audit |

---

## Success Metrics & KPIs

### By Phase

**Phase 1 Completion:**
- Observability: All logs JSON-structured and queryable
- Reliability: 95% of transient failures auto-recover
- Health check: <500ms response time

**Phase 2 Completion:**
- Dashboard: <3s load time, <1s live updates
- User adoption: 80% of ops team using dashboard daily
- MTTR (Mean Time To Resolve): reduced by 50%

**Phase 3 Completion:**
- Analytics: >95% accuracy on anomaly detection
- Cost savings: 10-15% reduction through optimization recommendations
- Data-driven decisions: 100% of strategy pivots backed by analytics

**Phase 4 Completion:**
- Automation: 90% of transient failures auto-resolved
- Operational overhead: reduced by 80% vs. current state
- Cost per video: reduced by 20% through dynamic resource allocation

### Overall Project Success (End of Q2 2026)

- **Reliability:** 99.9% video ingestion success rate
- **Efficiency:** Process 10k+ videos/day with <10% manual intervention
- **Cost:** <$0.01 per video processed
- **Observability:** <5 minute mean time to detect issues
- **Scalability:** Support 50+ concurrent source channels without redesign

---

## Deployment Strategy

### Infrastructure Requirements

**Phase 1:**
- Cloud Logging (GCP) or DataDog: $100-200/month
- Prometheus server or Stackdriver: $0 (GCP managed)
- **Total:** ~$200/month

**Phase 2:**
- Cloud Run for dashboard/API: $50-100/month
- Additional Firestore reads: $50-100/month
- **Total:** ~$150-200/month

**Phase 3:**
- BigQuery for analytics warehouse: $100-150/month
- **Total:** ~$100-150/month

**Phase 4:**
- Cloud Scheduler: $5-10/month
- Cloud Pub/Sub: $10-20/month
- Additional Cloud Run instances: $100-200/month
- **Total:** ~$115-230/month

**Cumulative Monthly Cost (all phases):** ~$565-780/month

### Deployment Steps (Per Phase)

**Phase 1:**
1. Add dependencies to `requirements.txt`
2. Create logging, metrics, retry modules
3. Deploy to existing orchestrator environment
4. Verify metrics collection in Prometheus/Stackdriver

**Phase 2:**
1. Create `frontend/` directory; scaffold React app
2. Deploy dashboard as Cloud Run service
3. Configure Firestore Change Streams
4. Load test with 10+ concurrent users

**Phase 3:**
1. Deploy BigQuery schema (or create Firestore collections)
2. Deploy analytics aggregation jobs to Cloud Scheduler
3. Add analytics queries to backend API
4. Train initial models on historical data

**Phase 4:**
1. Deploy Cloud Scheduler for job scheduling
2. Configure webhook endpoints
3. Deploy auto-remediation logic
4. Train load predictor on 30 days of data

---

## Documentation Requirements

### Per-Phase Deliverables

- **Architecture diagrams:** Data flow, component interactions
- **API documentation:** Swagger/OpenAPI for dashboard backend
- **Operations runbook:** How to configure alerts, run manual remediation, interpret dashboards
- **Deployment guide:** Step-by-step setup for production environments
- **Migration guide:** How to import existing Firestore data for analytics

### Ongoing Maintenance

- Monthly cost review and optimization
- Quarterly model retraining (Phase 3 & 4 ML components)
- Incident post-mortems with lessons learned

---

## Next Steps

1. **Review & Approval:** Stakeholder review of roadmap and effort estimates
2. **Resource Planning:** Assign engineers to phases; confirm timeline
3. **Phase 1 Kick-Off:** Begin implementation of observability foundation (target: next sprint)
4. **Monthly Checkpoints:** Review progress, adjust scope/timeline as needed

---

## Questions & Feedback

- **Prioritization:** Which phases add the most value? Should we reorder?
- **Constraints:** Are there hard deadlines for specific features?
- **Resources:** Can we allocate engineering capacity as planned?
- **Scope:** Any features missing from this roadmap?

Contact: [Engineering Lead] — [email/Slack]
