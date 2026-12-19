# Lead_Outreach_Automatizer

An open-source, self-hosted **B2B Lead Discovery, Enrichment, Scoring & Cold Email Outreach CRM** system.  
Designed to be both **human-friendly** and **AI-agent-readable**: any coding agent or developer reading this file can immediately understand the architecture, data flow, state machines, CLI commands, and extension points.

---

## 1. High-Level Overview

The project consists of two loosely coupled Python packages sharing a standardized CSV/XLSX interface:

1. **`lead_engine/` (Discovery, Enrichment & 100-Point Scoring CLI):**
   - Collects B2B companies from **Google Maps (via Apify)** or imports **Apollo.io / LeadMash CSVs**.
   - Runs **zero-cost local enrichment**: crawls company websites (OSB/industrial refs, ISO/TSE certifications, WhatsApp widgets, quote forms, corporate emails) and checks **DNS MX records** (detecting Microsoft 365 / Google Workspace SaaS usage).
   - Scores every company on a **deterministic 100-point scale**, filters out B2C/enterprise noise, and extracts the **Top 35% decision makers** with global deduplication.

2. **`outreach_app/` (Multi-Account Cold Email, Unified Inbox & 6-Column CRM Web App):**
   - FastAPI + SQLite + APScheduler web application (`http://127.0.0.1:8050`).
   - Manages **multiple sender mailboxes** (Google Workspace via **Gmail OAuth2** or **SMTP/IMAP App Password**) with per-account daily limits, Day-1 new-lead quotas, business hours, and randomized inter-send jitter.
   - **Safety-first by default:** `auto_send_enabled` defaults to `false` (manual Draft & Approval Queue) until explicitly enabled.
   - Includes **Unified Inbox** (reply + bounce + OOO detection), **6-column Tracking Panel**, **MillionVerifier once-only verification cache**, **Day-1 50/50 A/B Testing**, **Turkish gender-aware salutation (`{{hitap}}`)**, and **optional Gemini AI personalization**.

---

## 2. End-to-End Architecture & Data Flow

```text
[Source A: Apify Google Maps]       [Source B: Apollo.io + LeadMash CSV]
              \                                    /
               v                                  v
        +------------------------------------------------+
        |  lead_engine/ (Local Web + DNS/MX + 100-Pt)    |
        |  - Outputs: <batch>_sirketler.xlsx/.csv        |
        |             <batch>_karar_vericiler_top35.xlsx |
        +------------------------------------------------+
                                |
                                v  Import (.xlsx / .csv)
        +------------------------------------------------+
        |  outreach_app/ (FastAPI + SQLite + Scheduler)  |
        |  - MillionVerifier (Once-Only Cache)           |
        |  - Day 1/3/7/12 Templates & Balanced 50/50 A/B |
        |  - Draft Queue (Manual) or Auto-Send (Jitter)  |
        |  - Gmail OAuth2 / SMTP+IMAP -> Sticky Thread   |
        |  - Unified Inbox Sync -> Reply / Bounce Sync   |
        +------------------------------------------------+
```

---

## 3. Repository Structure

```text
Lead_Outreach_Automatizer/
├── baslat.bat                        # Windows 1-click launcher (Uvicorn on 127.0.0.1:8050)
├── requirements.txt                  # Python dependencies
├── requirements-dev.txt              # Test dependencies (pytest, httpx)
├── tests/                            # pytest suite (temporary DB, fake mail servers; never sends real mail)
├── .env.example                      # Template for APIFY_API_TOKEN, GEMINI_API_KEY, host/port
├── .gitignore                        # Excludes .env, *.key, *.db, *.xlsx, *.csv, input/, outputs/, data/
│
├── .agent/skills/
│   └── creating-apollo-links/        # Antigravity Skill + build_apollo_url.py CLI for Apollo/LeadMash URLs
│       ├── SKILL.md
│       └── scripts/build_apollo_url.py
│
├── lead_engine/
│   ├── config.example.json           # Reference configuration template
│   ├── config.json                   # Active configuration (sectors, queries, scoring keywords, roles)
│   ├── setup_wizard.py               # Interactive CLI wizard (`--setup`) for new users/machines
│   ├── run.py                        # Main CLI entrypoint (`--city`, `--region`, `--from-cache`, `--from-apollo-csv`, `--setup`)
│   ├── apify_collector.py            # Apify Google Maps + LinkedIn X-Ray runner with `excludeDatasets`
│   ├── apollo_importer.py            # Apollo/LeadMash CSV importer + email type classifier
│   ├── enricher.py                   # Parallel website crawler + DNS/MX cloud mail detector ($0 cost)
│   ├── scorer.py                     # 6-pillar 100-point scoring + transparent explanation generator
│   ├── decision_maker.py             # Top 35% selector + LinkedIn/web decision-maker matcher
│   ├── exporter.py                   # Styled 2-sheet Excel (.xlsx), UTF-8-SIG CSV & cost JSON exporter
│   └── state_manager.py              # Persistent dataset history, global dedup (`seen_contacts.json`), cost ledger
│
└── outreach_app/
    ├── app.py                        # FastAPI server, REST APIs, SQLite migrations & APScheduler lifecycle
    ├── config.py                     # Paths, OAuth scopes, Gemini key loader
    ├── security.py                   # Request guard: Host allow-list + cross-site (CSRF) protection
    ├── crypto.py                     # Fernet encryption for OAuth tokens and SMTP/IMAP passwords
    ├── database.py                   # SQLAlchemy engine & session setup (`outreach_app/data/outreach.db`)
    ├── models.py                     # ORM models: AppSetting, EmailAccount, Lead, SectorTemplate, OutreachCampaign, DraftMessage, InboxMessage, VerifiedEmailCache, AbTest
    ├── templates/index.html          # Single-page 7-tab dark UI
    └── services/
        ├── settings_service.py       # Settings store, TR business hours, spintax `{a|b}` renderer, 20 default templates
        ├── name_gender.py            # Turkish `{{hitap}}` resolver (`Bey` / `Hanım` / neutral / `<Company> Ekibi`)
        ├── email_service.py          # Gmail OAuth2 & SMTP/IMAP send/sync, Bounce & OOO classifier
        ├── scheduler_service.py      # Day 1/3/7/12 follow-up generator, sticky sender/thread, auto-rebalance, random-jitter bulk sender
        ├── import_service.py         # CSV/XLSX lead importer with generic-email filtering & MV cache lookup
        ├── verifier_service.py       # 8-thread MillionVerifier v3 client with permanent `VerifiedEmailCache`
        └── ai_service.py             # Optional 1-click Gemini (`gemini-4-hydrogen`) draft personalizer
```

---

## 4. Core Business Rules & State Machines (For AI Agents)

- **100-Point Lead Scoring (`lead_engine/scorer.py`):**
  - 6 Pillars: `ICP Fit (22)` + `OSB / Industrial Momentum (18)` + `Tech Readiness & Agility (18)` + `Reachability (18)` + `Decision-Maker & Growth (16)` + `Sector GTM Priority (8)`.
  - Segments: `A-Tier (80+)`, `B-Tier (60–79)`, `C-Tier (40–59)`, `D-Tier (1–39)`, `Elenmiş (0 / disqualified)`.
- **CRM Stages (`OutreachCampaign.stage`):**
  - `yazildi` (drafted) → `mail_gonderildi` (sent) → `cevap_geldi` (reply detected) → `gorusme` → `deneme` → `odeme`.
  - Terminal/paused stages: `bounce` (auto-set on bounce, also marks `Lead.mv_status = "invalid"` and `VerifiedEmailCache`) and `arsivlendi` (auto-set 3 days after Day 12 with no reply, or manually).
  - **Hard Guard:** `scheduler_service.py` cancels pending drafts and blocks sending for any campaign in `arsivlendi`, `bounce`, or `replied` state.
- **Sticky Sender & Threading:**
  - Multiple contacts at the same company are distributed across different connected sender accounts.
  - Day 3, 7, and 12 follow-ups for a given contact **always** use the same sender `account_id` and `gmail_thread_id` / `In-Reply-To` as Day 1.
- **Daily Quotas & Warm-Up Protection:**
  - `default_daily_limit` (default `20` total emails/account/day) and `daily_new_leads_limit` (default `2` during domain warm-up, `5` steady-state = `20 ÷ 4` sequence steps).
  - Unsent Day-1 drafts automatically rebalance to another active account with remaining Day-1 quota.
  - A follow-up is never sent sooner than 3 days (Day 7) or 4 days (Day 12) after the previous mail actually went out.
- **Exactly-Once Sending:**
  - A draft is claimed with one conditional `draft -> sending` update, so auto-send, bulk send and the "Gönder" button can never send it twice.
  - Failures before the server got the mail keep the draft queued and pause that account for 30 minutes. If the connection breaks mid-send, or the app stops mid-send, the draft becomes `failed` with a `BELİRSİZ:` ("may have been delivered") note and is only retried by hand.
- **Removing People & Drafts:**
  - Deleting a follow-up draft skips only that step (`skipped`). Deleting the Day 1 draft of someone never mailed returns the lead to "Hazır".
  - Anyone already mailed is archived instead of deleted, so they cannot be enrolled again by mistake.
- **Deleting a Sender Account:** credentials are wiped and the account is hidden; its mail history stays, its follow-ups stop and unsent Day 1 drafts move to other accounts. Connecting the same address again resumes them.
- **A/B Tests:** texts are locked once a test has sent mail (copy it to start a new one). Re-rendering queued drafts never touches hand-edited or AI-personalized ones.
- **Once-Only Verification (`VerifiedEmailCache`):**
  - Definitive MillionVerifier results (`ok`, `catch_all`, `invalid`, `disposable`) are cached permanently by email so no email is ever verified twice. Only `unverified` and `unknown` emails can be re-queried.

---

## 5. Quickstart (New Machine)

```powershell
# 1. Install dependencies
pip install -r requirements.txt

# 2. Run interactive setup wizard (creates lead_engine/config.json and .env)
python -m lead_engine.run --setup

# 3A. Run Google Maps lead discovery (requires APIFY_API_TOKEN in .env)
python -m lead_engine.run --city "Ankara"

# 3B. Or enrich & score an Apollo/LeadMash CSV ($0 Apify cost)
python -m lead_engine.run --from-apollo-csv "lead_engine/input/leads.csv" --batch-name "my_batch"

# 4. Launch the Outreach & CRM Web UI (http://127.0.0.1:8050)
.\baslat.bat
```

---

## 6. Key REST API Endpoints (`outreach_app/app.py`)

- **Dashboard & Settings:** `GET /api/dashboard`, `GET/PUT /api/settings`, `POST /api/scheduler/tick`
- **Accounts:** `GET /api/accounts`, `GET /api/oauth/google/start`, `POST /api/accounts/smtp`, `PATCH/DELETE /api/accounts/{id}`, `GET /api/accounts/{id}/delete-impact`, `POST /api/accounts/{id}/sync`
- **Tracking Panel:** `GET /api/tracking` (supports multi-stage `stages=...`, per-column filters), `POST /api/tracking`, `PATCH/DELETE /api/tracking/{id}`
- **Draft Queue:** `GET /api/drafts`, `PATCH/DELETE /api/drafts/{id}`, `POST /api/drafts/{id}/send`, `POST /api/drafts/{id}/retry` (failed drafts), `GET /api/drafts/digest`, `POST /api/drafts/send-bulk` (background random-jitter), `GET /api/drafts/send-bulk/status`, `POST /api/drafts/{id}/ai-personalize`
- **Unified Inbox:** `GET /api/inbox`, `POST /api/inbox/sync-all`, `POST /api/inbox/{id}/reply`, `DELETE /api/inbox/{id}` (soft-discard)
- **Leads & Verification:** `GET /api/leads`, `GET /api/leads/filter-options`, `POST /api/leads/import`, `POST /api/leads/enroll`, `POST /api/leads/verify-mv`, `GET /api/leads/verify-mv/status`, `POST /api/leads/archive`, `POST /api/leads/delete`
- **Templates & A/B Tests:** `GET/PUT /api/templates`, `GET/POST /api/ab-tests`, `PATCH/DELETE /api/ab-tests/{id}`, `POST /api/ab-tests/{id}/apply-winner`
- **Reports:** `GET /api/reports/overview`

---

## 7. Tests

```powershell
pip install -r requirements-dev.txt
python -m pytest
```

---

## 8. Security & Privacy Notes

- The web app has no login, so keep it on `127.0.0.1`. It rejects unknown `Host` headers and state-changing requests coming from other sites.
- `GET /api/settings` never returns stored secrets, only whether one is set (`<key>_set`).
- SMTP and IMAP connections verify the server certificate before the password is sent.
- Never commit `.env`, `outreach_app/data/` (`outreach.db`, `.fernet.key`), `lead_engine/input/`, or `lead_engine/outputs/`. All are excluded in `.gitignore`.
- All OAuth2 refresh tokens and SMTP/IMAP passwords are encrypted at rest with Fernet (`outreach_app/crypto.py`).
