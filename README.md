# OneGov #3 — Government Federated Inference Network

**We share computing power, not data.**  
A working control-plane and peer-to-peer execution prototype connecting four Dutch government Institution Gateways (**Gemeente**, **Provincie**, **Ministerie**, **Belastingdienst**) with **Broker 1** (intra-federation routing), **Broker 2** (external compliance gate for EU Commercial & Research compute), isolated **per-IG metadata ledgers**, and **GreenPT (EU)** audit explanations.

---

## 1. Quickstart (Run Locally in 2 Minutes)

### Prerequisites
- Python **3.12+**
- Project virtual environment installed from `tooling/` (`.venv` active)

### Step 1 — Start the 4 Institution Gateways (Terminal 1)
```powershell
cd tooling
python -m inferentienet.gateway --all
```
*Starts live mock gateways on ports `8101` (Ministerie), `8102` (Belastingdienst), `8103` (Provincie), and `8104` (Gemeente).*

### Step 2 — Start Broker 1 + Broker 2 Control Plane (Terminal 2)
From the repository root (with `.venv` active):
```powershell
# Optional: enable live GreenPT (EU) audit explanations (kept in memory only, never committed)
$env:GREENPT_API_KEY = "your-greenpt-api-key"

python broker/server.py
```

### Step 3 — Open the Live Dashboard
Open **`http://127.0.0.1:8300/`** in your browser.  
Click any of the **7 preset scenarios**, drag any institution's **load slider**, toggle **Day 10:00 / Night 02:00**, click any column's **`⛁` database badge** to inspect its isolated actuals ledger, or click **`Explain Last (GreenPT EU)`** for an instant audit summary.

---

## 2. How the System Operates

### How do the Brokers route work without ever seeing sensitive data?
The network enforces a strict **Control-Plane / Data-Plane split**:

![Federated & External Network Topology](5d361447-7685-421e-885f-6fd1bd793efd.jpg)

1. **Local-First Check (Origin IG):** Before contacting any broker, the requesting Institution Gateway checks its own live capacity (`GET /federation/v1/status`). If it hosts the required model and stays below `85%` load, the job executes locally inside its own **Column** (`EUR 0.00`; brokers stay idle).
2. **Metadata Request (`Q` — Blue):** When an institution overflows or lacks the required model, it strips the prompt locally and sends **metadata only** (`org`, `data_class`, `tier`, `task`, token counts) to `POST /broker/plan`. Broker 1 rejects any payload containing `prompt` or `messages` with `HTTP 400`.
3. **Routing & Cost Map (`A(i)` — Green):** Broker 1 evaluates live partner capacity (`I`) and returns a ranked routing map (`A(i)`) with direct peer endpoints, backup sites, and deterministic scores back to the requesting IG.
4. **Direct Peer-to-Peer Execution (`Direct P2P` — Dashed Black):** The requesting IG sends the prompt directly to the winning partner's `/federation/v1/chat/completions` endpoint (automatically failing over to backup `#2` on `429`), then sends an anonymized token/EUR receipt to `/broker/settle`.

Because prompts never touch Broker 1 or Broker 2, **neither broker processes personal data or carries a GDPR processor role** (GDPR Art. 5(1)(c), 25). The requesting body remains data controller (GDPR Art. 4(7), 5(2), 24), while the executing partner acts strictly as a processor on instruction under the federation contract (GDPR Art. 28, 32 / BIO2).

---

### How does the cost function pick the optimal partner?
Broker 1's stateless engine (`tooling/inferentienet/cost_tool.py`) scores every eligible peer deterministically (**lowest score wins**) across four attributes:

- **Priority Tier:** Strict queue ordering — `kritiek` (P1, emergency solidarity reserve) → `interactief` (P2) → `batch` (P3).
- **Server Load:** Soft penalty above `60%` utilisation; hard receiving protection cap at `85%`.
- **Time / Delay:** Expected queue wait + runtime compared to the tier's latency norm.
- **Tariff & Sovereignty:** GPU-hour price weighted by sovereignty preference (`overheid 0.1` < `onderzoek 0.3` < `commercieel 1.0`).

For multi-job overflow cycles, `allocate_batch` reserves capacity sequentially on a temporary working snapshot so concurrent jobs spill naturally across partners with **zero double-booking**.

---

### When does Broker 2 escalate outside the Federation?
When all eligible government peers are protected (`>= 85%` load), Broker 1 checks the job's legal data class:

- **`bijzonder` (Tax / Art. 67 AWR, GDPR Art. 9–10) & unknown labels:** Blocked fail-closed (`403`) inside the originating institution's **Column**. Never enters the federation.
- **`vertrouwelijk` (Confidential / personal data):** Strictly restricted to government peers inside the Federation; never escalated to Broker 2.
- **`intern` & `openbaar`:** Broker 1 sends **Command `C` (Purple)** to **Broker 2**. Broker 2 independently verifies contract rules (EU jurisdiction, Zero Data Retention, No-Training, external budget, and night availability windows), scores **Commercial Compute (`eu-cloud`)** and **Research Compute (`onderzoek-ai`, open 22:00–06:00 for batch)**, and returns **Answer `A(b)` (Teal)** to Broker 1.

---

### How are legal accountability, forecasting actuals, and audits handled?

#### 1. Isolated Per-IG Metadata Databases (Controller-Only Retention)
Each Institution Gateway maintains its own append-only CSV ledger (`broker/ig_ledgers/<org>_actuals.csv`), accessible via the **`⛁`** badge on each Column:

![IG Local Metadata Database Modal](a69b744f-7d13-4936-8328-fdcad4ffdb9d.jpg)

- **Origin-only recording (GDPR Art. 4(7), 5(2), 30):** Captures priority, job type, data class, outcome (`LOCAL`, `REROUTED_FEDERATION`, `REROUTED_EXTERNAL`, `BLOCKED_TO_COLUMN`), exact execution window (`from_time → till_time`), duration/GPU-seconds, EUR cost, and the rule applied — **exclusively for jobs originating from that institution**.
- **Zero retention on executing peers (GDPR Art. 28):** When Belastingdienst processes a job for Gemeente, Gemeente's ledger records the transfer while Belastingdienst's database retains **0 records** for that guest job.

#### 2. Settlement Ledger & GreenPT (EU) Audit Explanations
Every completed transfer updates the anonymized **Settlement Ledger** (EUR and tokens per route, supporting cost-price public-public cooperation under *Aanbestedingswet* Art. 2.24c). Clicking **`Explain Last (GreenPT EU)`** sends only content-free routing metadata to GreenPT's EU endpoint (`https://api.greenpt.ai/v1`) for an instant audit summary:

![GreenPT EU Audit Explanation](67f7ec65-dbfa-47eb-8706-b06c69d8f90d.jpg)

---

### Built-In Demo Scenarios

![Run Scenarios & Manual Request Configuration](73d97bf0-8357-44a9-833a-5cc9d5640be8.jpg)

| # | Scenario | What It Demonstrates |
|---|---|---|
| **1** | **Local First (M1)** | Gemeente handles a small `classificeren` job locally inside its own Column (`EUR 0.00`, brokers untouched). |
| **2** | **Everyday Federation (M1)** | Gemeente lacks a medium model → `Q → Broker 1 → A(i)` → Direct P2P to optimal partner (`uvo-rc1`). |
| **3** | **Legal Boundary (Art. 67)** | Belastingdienst overflows at `95%` with `bijzonder` data → hard `403` block inside its Column, logged for audit. |
| **4** | **Emergency Enforcement** | Belastingdienst at `95%`; Provincie's `kritiek` analysis routes P2P via the solidarity reserve. |
| **5** | **Commercial Overflow (Broker 2)** | Gov peers at `90%`; Broker 1 sends `C` → Broker 2 routes `intern` P2P to EU Commercial Compute (`eu-cloud`). |
| **6** | **Night Research Batch (Broker 2)** | Clock switches to `02:00`; Broker 2 routes `openbaar` batch to low-cost Research Compute (`onderzoek-ai`). |
| **7** | **Priority Queue (`P1 → P3`)** | Enqueues `batch`, `interactief`, and `kritiek` metadata out of order; flushing executes strictly `P1 → P2 → P3`. |

---

### Transparency: Real vs. Simulated
- **Real:** HTTP control-plane APIs (`broker/server.py`, `broker/broker2.py`), local-first & P2P client (`broker/ig_executor.py`), deterministic cost engine (`tooling/inferentienet/cost_tool.py`), fail-closed legal gates, isolated per-IG CSV actuals databases (`broker/ig_datastore.py`), and live GreenPT (EU) audit calls (`broker/explainer.py`).
- **Simulated:** GPU inference responses, utilisation decay, and tariff schedules from `data/network.yaml` and `data/policy.yaml` (all simulated responses explicitly carry `"simulated": true`).
