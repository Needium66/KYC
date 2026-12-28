# KYC — Production Architecture & Deployment Guide

---

## 1. PLATFORM OVERVIEW

KYC is an autonomous, AI-powered Know Your Customer platform with speed, completeness, security, and regulatory coverage.

**Core Stack:**
- **AI Agent:** Google Gemini 2.0 (via Vertex AI)
- **Backend:** Python (FastAPI) on Google Cloud Run
- **Frontend:** React + Firebase Hosting
- **Database:** Google Cloud Firestore
- **Document Storage:** Google Cloud Storage (AES-256, CMEK)
- **Authentication:** Firebase Auth (MFA enforced)
- **Messaging:** Google Cloud Pub/Sub
- **Secrets:** Google Secret Manager

---

## 2. ARCHITECTURE DIAGRAM

```
Customer Browser / Mobile App
          │
          ▼
  Firebase Hosting (CDN)
  React Frontend
          │
          ├── Firebase Auth (MFA)
          │
          ▼
  Cloud Load Balancer (HTTPS/TLS 1.3)
          │
          ▼
  Cloud Run: kyc-api (FastAPI)
          │
     ┌────┴─────────────────────────────────┐
     │                                       │
     ▼                                       ▼
Firestore DB                    Cloud Run: kyc-agent
(KYC sessions,                  (Gemini 2.0 Orchestrator)
 audit trail,                           │
 compliance)                    ┌───────┴────────────────────────┐
     │                          │                                 │
     ▼                          ▼                                 ▼
Cloud Storage              3rd Party APIs                  Pub/Sub Topics
(Documents AES-256)        ┌─────────────┐              ┌──────────────────┐
                           │ Shufti Pro  │              │ kyc-completed     │
                           │ Middesk     │              │ kyc-docs-needed   │
                           │ Checkr      │              │ kyc-alert         │
                           │ ComplyAdv.  │              │ kyc-sar-flag      │
                           │ Veri-Tax    │              └──────────────────┘
                           │ OpenCorp.   │
                           │ FinCEN API  │              Cloud Functions
                           │ Experian    │              (Email/SMS notifications)
                           └─────────────┘
```

---

## 3. KYC PROCESS FLOWS

### 3A. Personal KYC (Avg: 4-8 minutes, fully autonomous)

```
STEP 1: Customer submits personal KYC form (React wizard)
STEP 2: Firebase Auth MFA verification (SMS OTP)
STEP 3: AI Agent triggered via Cloud Run
STEP 4: Shufti Pro — Document + biometric scan (real-time)
STEP 5: ComplyAdvantage — OFAC/SDN + PEP + Adverse Media screen
STEP 6: Checkr — Criminal background check (if risk score > 40)
STEP 7: Risk Score calculation (0-100)
STEP 8: Auto-decision:
        └── Score 0-30  → AUTO APPROVE + CDD standard
        └── Score 31-60 → Manual CDD review queue
        └── Score 61-100 → EDD required (agent requests docs)
        └── OFAC hit    → AUTO REJECT + SAR flagged
STEP 9: Customer notified via Email (SendGrid) + SMS (Twilio)
STEP 10: Audit trail persisted to Firestore (immutable)
```

### 3B. Business KYC (Avg: 12-20 minutes, fully autonomous)

```
STEP 1:  Customer submits business KYC form with UBO disclosure
STEP 2:  AI Agent validates: beneficial ownership ≤ 100%
STEP 3:  Middesk API — Business entity verification
STEP 4:  OpenCorporates — Secretary of State check (all 50 states)
STEP 5:  Veri-Tax — IRS EIN/TIN verification
STEP 6:  FinCEN BOI Registry — Corporate Transparency Act check
STEP 7:  OFAC/PEP screen on business entity name
STEP 8:  For each beneficial owner (≥25% ownership):
         ├── Shufti Pro identity + biometrics
         ├── OFAC/PEP screen
         └── Checkr background check
STEP 9:  Experian Business — Credit report
STEP 10: Composite risk score calculation with all factors
STEP 11: Auto-routing (same as personal + EDD for high-risk industries)
STEP 12: High-risk flags auto-escalate:
         ├── MSB (Money Services Business) → Mandatory EDD
         ├── Cannabis → Mandatory EDD + human review
         ├── Crypto/VASP → Mandatory EDD + FATF Travel Rule check
         └── International operations → Enhanced screening
STEP 13: Document extraction via Gemini Vision (auto-reads submitted docs)
STEP 14: Final decision + notification + audit trail
```

---

## 4. REGULATORY COMPLIANCE FRAMEWORK

| Regulation | Requirement | KYC Implementation |
|---|---|---|
| BSA (31 U.S.C. 5311) | CIP, CDD, SAR, CTR | Full CIP, automated CDD/EDD, SAR pipeline |
| USA PATRIOT Act §326 | Customer ID Program | Biometric + doc verification |
| FinCEN CDD Rule (31 CFR 1010.230) | Beneficial Ownership | UBO disclosure + FinCEN BOI check |
| Corporate Transparency Act | BOI Filing | FinCEN BOI registry API lookup |
| OFAC/SDN Compliance | Sanctions screening | ComplyAdvantage real-time |
| FATF Recommendations 10-12 | AML/KYC standards | PEP + enhanced screening |
| Dodd-Frank Act | Consumer protection | CFPB-compliant disclosures |
| GLBA (Privacy) | Data protection | Firestore + GCS encryption |
| FCRA | Background checks | Checkr (FCRA-compliant) |
| ECOA | Fair lending | Bias-audited AI model |

---

## 5. THIRD-PARTY INTEGRATIONS

### Identity Verification
- **Shufti Pro** — Biometric face match, liveness detection, document OCR, 3000+ document types from 230+ countries

### Business Entity Verification
- **Middesk** — US business registry, SOS filings, UCC liens, watchlists, EIN validation
- **OpenCorporates** — 200M+ global companies, all 50 US Secretary of State registries

### Sanctions & Compliance Screening
- **ComplyAdvantage** — Real-time OFAC SDN, EU/UN sanctions, PEP, Adverse Media (600M+ profiles)

### Criminal Background Checks
- **Checkr** — Federal/state criminal courts, sex offender registry, global watchlists, employment history

### Tax Verification
- **Veri-Tax** — IRS TIN/EIN direct verification, ITIN validation, SSN trace

### Regulatory Databases
- **FinCEN BOI API** — Corporate Transparency Act beneficial ownership registry
- **SAM.gov API** — Government debarment/exclusion database
- **PACER** — Federal court records

### Business Credit
- **Experian Business** — Business credit scores, payment history, bankruptcies, liens

### Communications
- **SendGrid** — Transactional email (KYC status, doc requests, approvals)
- **Twilio** — SMS OTP, status notifications

---

## 6. SECURITY ARCHITECTURE

### Data Encryption
- **At rest:** AES-256 via Google Cloud KMS (CMEK — Customer Managed Encryption Keys)
- **In transit:** TLS 1.3 only, HSTS enforced
- **Database:** Firestore field-level encryption for SSN, DOB, EIN fields

### Access Control
- **Firebase Auth:** MFA required for all users (TOTP or SMS)
- **Service Accounts:** Least-privilege IAM for each Cloud Run service
- **VPC Service Controls:** Perimeter around Firestore + GCS
- **Secret Manager:** API keys never in code, rotated automatically

### Document Security
- **Signed URLs:** 15-minute expiry for all document uploads
- **Virus Scanning:** Cloud Functions scans each uploaded document
- **DLP API:** PII detection before storage indexing

### Audit & Monitoring
- **Cloud Audit Logs:** All Firestore reads/writes logged
- **Immutable Audit Trail:** Firestore append-only audit collection
- **Cloud Armor:** WAF, DDoS protection on Load Balancer
- **SIEM:** Chronicle Security (Google) for threat detection

---

## 7. DEPLOYMENT GUIDE

> **Note:** Every section below shows the original Bash command first, followed by the
> PowerShell equivalent. Both call the same underlying `gcloud`, `gsutil`, `firebase`,
> and `npm` CLIs — only the shell syntax differs. Run all PowerShell commands in a
> PowerShell 7+ terminal (`pwsh`) or the VS Code integrated terminal set to PowerShell.

---

### Prerequisites

**Bash**
```bash
gcloud components install beta
npm install -g firebase-tools

gcloud config set project $project_name
firebase use $project_name
```

**PowerShell**
```powershell
gcloud components install beta
npm install -g firebase-tools

gcloud config set project $project_name
firebase use $project_name
```

> These commands are identical in both shells. No translation needed.

---

### Enable GCP Services

**Bash**
```bash
gcloud services enable \
  run.googleapis.com \
  firestore.googleapis.com \
  storage.googleapis.com \
  pubsub.googleapis.com \
  secretmanager.googleapis.com \
  aiplatform.googleapis.com \
  cloudbuild.googleapis.com \
  cloudkms.googleapis.com \
  dlp.googleapis.com
```

**PowerShell**
```powershell
# PowerShell uses backtick ` for line continuation, not backslash \
gcloud services enable `
  run.googleapis.com `
  firestore.googleapis.com `
  storage.googleapis.com `
  pubsub.googleapis.com `
  secretmanager.googleapis.com `
  aiplatform.googleapis.com `
  cloudbuild.googleapis.com `
  cloudkms.googleapis.com `
  dlp.googleapis.com
```

---

### Firestore Setup

**Bash**
```bash
gcloud firestore databases create --region=us-central1
firebase deploy --only firestore:rules
```

**PowerShell**
```powershell
gcloud firestore databases create --region=us-central1
firebase deploy --only firestore:rules
```

> These commands are identical in both shells.

---

### GCS Bucket

**Bash**
```bash
gsutil mb -l us-central1 gs://$project_name-kyc-documents
gsutil cors set infrastructure/cors.json gs://$project_name-kyc-documents
gsutil iam ch serviceAccount:$project-api-sa@...:objectCreator gs://$project_name-kyc-documents
```

**PowerShell**
```powershell
gsutil mb -l us-central1 gs://$project_name-kyc-documents
gsutil cors set infrastructure/cors.json gs://$project_name-kyc-documents

# PowerShell note: the colon inside the --iam argument is fine here because it is
# passed as a single string argument to gsutil, not interpreted by PowerShell.
gsutil iam ch serviceAccount:$project-api-sa@...:objectCreator gs://$project_name-kyc-documents
```

---

### Deploy Backend API

**Bash**
```bash
cd backend
gcloud builds submit --tag gcr.io/$project_name/kyc-api
gcloud run deploy $project-api \
  --image gcr.io/$project_name/kyc-api \
  --region us-central1 \
  --platform managed \
  --service-account $project-api-sa@$project_name.iam.gserviceaccount.com \
  --no-allow-unauthenticated \
  --min-instances 1 \
  --max-instances 100 \
  --memory 4Gi \
  --cpu 4 \
  --timeout 300
```

**PowerShell**
```powershell
# Use Push-Location / Pop-Location instead of cd so the working directory
# is restored automatically after the commands finish.
Push-Location backend

gcloud builds submit --tag gcr.io/$project_name/kyc-api

gcloud run deploy $project-api `
  --image gcr.io/$project_name/kyc-api `
  --region us-central1 `
  --platform managed `
  --service-account $project-api-sa@$project_name.iam.gserviceaccount.com `
  --no-allow-unauthenticated `
  --min-instances 1 `
  --max-instances 100 `
  --memory 4Gi `
  --cpu 4 `
  --timeout 300

Pop-Location
```

---

### Deploy AI Agent

**Bash**
```bash
cd agents
gcloud builds submit --tag gcr.io/$project_name/kyc-agent
gcloud run deploy $project-agent \
  --image gcr.io/$project_name/kyc-agent \
  --region us-central1 \
  --no-allow-unauthenticated \
  --memory 8Gi \
  --cpu 8 \
  --timeout 600 \
  --max-instances 50
```

**PowerShell**
```powershell
Push-Location agents

gcloud builds submit --tag gcr.io/$project_name/kyc-agent

gcloud run deploy $project-agent `
  --image gcr.io/$project_name/kyc-agent `
  --region us-central1 `
  --no-allow-unauthenticated `
  --memory 8Gi `
  --cpu 8 `
  --timeout 600 `
  --max-instances 50

Pop-Location
```

---

### Store API Keys in Secret Manager

**Bash**
```bash
echo -n "YOUR_SHUFTI_CLIENT_ID" | gcloud secrets create SHUFTI_CLIENT_ID --data-file=-
echo -n "YOUR_MIDDESK_API_KEY"  | gcloud secrets create MIDDESK_API_KEY --data-file=-
echo -n "YOUR_CHECKR_API_KEY"   | gcloud secrets create CHECKR_API_KEY --data-file=-
echo -n "YOUR_COMPLYADVANTAGE"  | gcloud secrets create OFAC_API_KEY --data-file=-
echo -n "YOUR_VERITAX_KEY"      | gcloud secrets create VERITAX_API_KEY --data-file=-
echo -n "YOUR_OPENCORP_KEY"     | gcloud secrets create OPENCORPORATES_API_KEY --data-file=-
echo -n "YOUR_EXPERIAN_KEY"     | gcloud secrets create EXPERIAN_API_KEY --data-file=-
```

**PowerShell**
```powershell
# PowerShell has no echo -n pipe to stdin for gcloud.
# Instead, write each secret value to a temp file, pass that to --data-file,
# then delete the temp file immediately so the value is never left on disk.

function Set-GcpSecret($SecretName, $SecretValue) {
    $tmp = Join-Path $env:TEMP "$SecretName.tmp"
    [System.IO.File]::WriteAllText($tmp, $SecretValue, [System.Text.Encoding]::UTF8)
    gcloud secrets create $SecretName --data-file=$tmp
    Remove-Item $tmp -Force
}

Set-GcpSecret "SHUFTI_CLIENT_ID"       "YOUR_SHUFTI_CLIENT_ID"
Set-GcpSecret "MIDDESK_API_KEY"        "YOUR_MIDDESK_API_KEY"
Set-GcpSecret "CHECKR_API_KEY"         "YOUR_CHECKR_API_KEY"
Set-GcpSecret "OFAC_API_KEY"           "YOUR_COMPLYADVANTAGE_KEY"
Set-GcpSecret "VERITAX_API_KEY"        "YOUR_VERITAX_KEY"
Set-GcpSecret "OPENCORPORATES_API_KEY" "YOUR_OPENCORP_KEY"
Set-GcpSecret "EXPERIAN_API_KEY"       "YOUR_EXPERIAN_KEY"
```

> Replace each `"YOUR_..."` placeholder with the real key value before running,
> or use `Read-Host -AsSecureString` to enter them interactively without values
> appearing in your terminal history.

---

### Deploy Frontend

**Bash**
```bash
cd frontend
npm install && npm run build
firebase deploy --only hosting
```

**PowerShell**
```powershell
Push-Location frontend

npm install
npm run build
firebase deploy --only hosting

Pop-Location
```

> `&&` (run next command only if previous succeeded) is supported in PowerShell 7+.
> The separate lines above work in all PowerShell versions and are the safer choice.

---

### Set up Pub/Sub Topics

**Bash**
```bash
for topic in kyc-completed kyc-docs-requested kyc-document-uploaded kyc-verification-updated kyc-alert; do
  gcloud pubsub topics create $topic
done
```

**PowerShell**
```powershell
# PowerShell uses foreach instead of a bash for loop.
$topics = @(
    "kyc-completed",
    "kyc-docs-requested",
    "kyc-document-uploaded",
    "kyc-verification-updated",
    "kyc-alert"
)

foreach ($topic in $topics) {
    gcloud pubsub topics create $topic
}
```

---

## 8. FEATURES

| Feature | KYC |
|---|---|---|
| Processing Time | 3-7 business days | 4-20 minutes (AI) |
| Requires Branch Visit | Sometimes | Never |
| Requires Bank Staff | Always | Never (fully autonomous) |
| Biometric Verification | Limited | Real-time face + liveness |
| SoS Verification | Manual | All 50 states automated |
| FinCEN BOI Check | Manual | Automated API |
| OFAC Screening | Batch | Real-time |
| Risk Scoring | Opaque | Transparent, explainable |
| EDD Automation | Manual review | AI-guided EDD flow |
| Audit Trail | Internal only | Immutable, customer-accessible |
| 24/7 Processing | No | Yes |
| AI Agent Chat | No | Yes — Gemini powered |
| Multi-language | Limited | 50+ languages (Shufti) |

---

## 9. ENVIRONMENT VARIABLES

```env
# GCP
GCP_PROJECT_ID=$project_name
GCP_LOCATION=us-central1
AGENT_SERVICE_URL=https://$project-agent-xxxxx-uc.a.run.app

# Firebase (Frontend)
REACT_APP_FIREBASE_API_KEY=...
REACT_APP_FIREBASE_AUTH_DOMAIN=$project.firebaseapp.com
REACT_APP_FIREBASE_PROJECT_ID=$project_name
REACT_APP_FIREBASE_STORAGE_BUCKET=$project_name.appspot.com
REACT_APP_FIREBASE_MESSAGING_SENDER_ID=...
REACT_APP_FIREBASE_APP_ID=...

# Backend API URL
REACT_APP_API_URL=https://$project-api-xxxxx-uc.a.run.app

# All API keys are stored in Google Secret Manager, NOT in env vars
```

---

## 10. POWERSHELL QUICK REFERENCE

A summary of the key syntax differences between Bash and PowerShell used in this guide.

| Bash | PowerShell | Notes |
|---|---|---|
| `\` (line continuation) | `` ` `` (backtick) | Must be the very last character on the line — no trailing space |
| `cd backend` | `Push-Location backend` | `Pop-Location` restores the previous directory automatically |
| `echo -n "val" \| cmd` | Write value to temp file, pass `--data-file=path` | PowerShell stdin piping to external CLIs is less reliable |
| `for x in a b c; do ... done` | `foreach ($x in @("a","b","c")) { ... }` | PowerShell array loops |
| `&&` (conditional chain) | Separate lines, or `&&` in PowerShell 7+ only | Safer to use separate lines for all versions |
| `$VAR` | `$VAR` | Variable syntax is identical |
| `command --flag value` | `command --flag value` | All gcloud / gsutil / firebase / npm flags are identical |