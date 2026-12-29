# Unhinted

AI marketing assistant for Hong Kong brands: background market-signal ingestion paired with user-guided sessions from chat through recommendation, preview, and human-confirmed publishing.

## Language

### Deployment & Scaling

**Deployment Mode**:
Who operates the installation — either self-hosted on-premises or vendor-hosted cloud.
_Avoid_: Scale tier, replica mode

**Scale Topology**:
Whether the API runs as a single process or across multiple concurrent replicas. Independent of Deployment Mode.
_Avoid_: Cloud mode, on-prem mode

### Session Execution

**Session Lease**:
Exclusive right to run one in-flight operation on a Session (a Turn, an Image Operation, an MCP Run, or a Deletion). At most one active lease exists per Session.
_Avoid_: Turn lock, registry entry

**Turn**:
A single conversational execution on a Session (sending a message, choosing a parked angle, or resuming parked image generation) that can be cancelled via Stop.
_Avoid_: Run, operation, request

**Image Operation**:
A non-conversational media mutation on a Session's preview (regenerating an image, revising an image plan's direction, or uploading media). Holds a Session Lease to prevent races, but is not cancellable via Stop.
_Avoid_: Image turn, turn

**MCP Run**:
A background drafting workflow initiated by an external MCP client that may span multiple consecutive Turns (such as auto-answering parked gates) under one OAuth grant.
_Avoid_: Pending turn, MCP turn

### Background Work

**Background Job**:
A queued unit of off-request work in Postgres (`hot_search`, `promote_signals`, `questions`, `attachment_ingest`, `attachment_embed`), claimed by a worker process under a time-bounded lease.
_Avoid_: Task, worker run

**Question Run**:
A single per-company execution record of the recommended-questions graph, used for deduplication and admin cost/step tracing. Created inside a `questions` Background Job (or a CLI run); it is not the queue entry or the concurrency unit.
_Avoid_: Question job, worker job

### Market Signals & Safety

**Official Signal**:
A territory-wide, holiday- or work-disrupting event or upcoming calendar milestone from authoritative Hong Kong sources, tracked by lifecycle state (`potential`, `active`, `expired`) rather than raw fetch time.
_Avoid_: Breaking trend, HKO alert, raw news

**Safety Incident**:
A casualty, disaster, or severe accident record stored outside the signal pool for a bounded window so the draft reviewer can block incident-adjacent or tone-deaf copy without leaking into recommendations.
_Avoid_: Blackout signal, dropped trend, negative signal

**Live Question**:
A short-lived recommended question generated on demand for an active breaking Official Signal and prepended to a company's landing questions until the signal expires.
_Avoid_: Flash card, breaking prompt, urgent question

### External Knowledge

**Knowledge Source**:
An organization-registered, read-only external knowledge endpoint (such as a customer RAG or ontology service) whose allowed lookup capabilities are approved by an organization administrator.
_Avoid_: Outbound MCP, external MCP, KB plugin

**Knowledge Grant**:
An individual user's delegated authorization to query a specific Knowledge Source under their own identity and access rights.
_Avoid_: MCP OAuth, user token, MCP connection
