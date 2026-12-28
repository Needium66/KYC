# =============================================================
# deploy.ps1 - KYC Single Deploy Script
# =============================================================
# Usage from your PowerShell terminal at the project root:
#
#   Full deploy (backend + agent + frontend + infrastructure):
#     .\deploy.ps1
#
#   Backend + Agent only:
#     .\deploy.ps1 -Target backend,agent
#
#   Frontend only:
#     .\deploy.ps1 -Target frontend
#
#   Infrastructure only (Firestore, GCS, Pub/Sub, Secrets):
#     .\deploy.ps1 -Target infrastructure
#
#   Backend + Agent + Infrastructure (no frontend):
#     .\deploy.ps1 -Target backend,agent,infrastructure
#
#   Skip confirmation prompts (for CI):
#     .\deploy.ps1 -Force
# =============================================================

param(
    [string[]]$Target = @("backend", "agent", "frontend", "infrastructure"),
    [switch]$Force
)

$ErrorActionPreference = "Continue"

# -------------------------------------------------------------
# CONFIGURATION - Edit these values before first run
# -------------------------------------------------------------
$PROJECT_ID    = "$project_id"
$REGION        = "us-central1"
$FIREBASE_PROJ = "$firebase_project_id"

$API_SERVICE   = "kyc-api"
$AGENT_SERVICE = "kyc-agent"
$API_IMAGE     = "us-central1-docker.pkg.dev/$PROJECT_ID/kyc-docker/kyc-api"
$AGENT_IMAGE   = "us-central1-docker.pkg.dev/$PROJECT_ID/kyc-docker/kyc-agent"
$BUCKET        = "$PROJECT_ID-kyc-documents"

$API_SA        = "kyc-api-sa@$PROJECT_ID.iam.gserviceaccount.com"
$AGENT_SA      = "kyc-agent-sa@$PROJECT_ID.iam.gserviceaccount.com"

# -------------------------------------------------------------
# HELPERS
# -------------------------------------------------------------
function Write-Step { param($m) Write-Host "" ; Write-Host "  >> $m" -ForegroundColor Cyan }
function Write-Ok   { param($m) Write-Host "  [OK] $m" -ForegroundColor Green }
function Write-Warn { param($m) Write-Host "  [WARN] $m" -ForegroundColor Yellow }
function Write-Fail { param($m) Write-Host "  [FAIL] $m" -ForegroundColor Red }

function Invoke-Cmd {
    param([string]$Cmd)
    Write-Host "  > $Cmd" -ForegroundColor DarkGray
    Invoke-Expression $Cmd
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Command failed: $Cmd"
        exit 1
    }
}

function Confirm-Continue {
    param([string]$Prompt)
    if ($Force) { return $true }
    $ans = Read-Host "`n  $Prompt [y/N]"
    if ($ans -notin @("y", "Y")) {
        Write-Warn "Skipped."
        return $false
    }
    return $true
}

# -------------------------------------------------------------
# BANNER
# -------------------------------------------------------------
Write-Host ""
Write-Host "  ================================================" -ForegroundColor Cyan
Write-Host "  KYC - Deploy" -ForegroundColor Cyan
Write-Host "  Project : $PROJECT_ID" -ForegroundColor Cyan
Write-Host "  Region  : $REGION" -ForegroundColor Cyan
Write-Host "  Targets : $($Target -join ', ')" -ForegroundColor Cyan
Write-Host "  ================================================" -ForegroundColor Cyan
Write-Host ""

# -------------------------------------------------------------
# PRE-FLIGHT - verify required tools
# -------------------------------------------------------------
Write-Step "Pre-flight checks"

foreach ($tool in @("gcloud", "firebase")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        Write-Fail "$tool is not installed or not in PATH."
        exit 1
    }
    Write-Ok "$tool found"
}

if (($Target -contains "backend") -or ($Target -contains "agent")) {
    if (-not (Get-Command "docker" -ErrorAction SilentlyContinue)) {
        Write-Fail "docker is not installed or not in PATH."
        exit 1
    }
    docker info > $null 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Docker Desktop is not running. Please start it and try again."
        exit 1
    }
    Write-Ok "Docker daemon is running"
}

Invoke-Cmd "gcloud config set project $PROJECT_ID"
Write-Ok "GCP project set to $PROJECT_ID"

# -------------------------------------------------------------
# INFRASTRUCTURE
# -------------------------------------------------------------
if ($Target -contains "infrastructure") {

    Write-Host ""
    Write-Host "  == INFRASTRUCTURE ==" -ForegroundColor Magenta

    Write-Step "Enabling GCP APIs"
    Invoke-Cmd "gcloud services enable run.googleapis.com firestore.googleapis.com storage.googleapis.com pubsub.googleapis.com secretmanager.googleapis.com aiplatform.googleapis.com cloudbuild.googleapis.com cloudkms.googleapis.com dlp.googleapis.com containerregistry.googleapis.com --project=$PROJECT_ID"
    Write-Ok "APIs enabled"

    Write-Step "Creating service accounts"
    gcloud iam service-accounts create "kyc-api-sa" `
        --display-name="KYC API SA" `
        --project=$PROJECT_ID 2>&1 | Out-Null
    gcloud iam service-accounts create "kyc-agent-sa" `
        --display-name="KYC Agent SA" `
        --project=$PROJECT_ID 2>&1 | Out-Null
    Write-Ok "Service accounts ready"

    Write-Step "Setting IAM roles"
    $apiRoles = @(
        "roles/datastore.user",
        "roles/storage.objectAdmin",
        "roles/pubsub.publisher",
        "roles/secretmanager.secretAccessor",
        "roles/run.invoker"
    )
    foreach ($role in $apiRoles) {
        gcloud projects add-iam-policy-binding $PROJECT_ID `
            --member="serviceAccount:$API_SA" `
            --role=$role --condition=None --quiet 2>&1 | Out-Null
    }
    $agentRoles = @(
        "roles/datastore.user",
        "roles/pubsub.publisher",
        "roles/secretmanager.secretAccessor",
        "roles/aiplatform.user",
        "roles/storage.objectViewer"
    )
    foreach ($role in $agentRoles) {
        gcloud projects add-iam-policy-binding $PROJECT_ID `
            --member="serviceAccount:$AGENT_SA" `
            --role=$role --condition=None --quiet 2>&1 | Out-Null
    }
    Write-Ok "IAM roles assigned"

    Write-Step "Creating Firestore database"
    gcloud firestore databases create --location=$REGION --project=$PROJECT_ID 2>&1 | Out-Null
    Write-Ok "Firestore ready"

    $rulesFile = Join-Path $PSScriptRoot "infrastructure\firestore.rules"
    if (Test-Path $rulesFile) {
        Write-Step "Deploying Firestore security rules"
        Invoke-Cmd "firebase deploy --only firestore:rules --project=$FIREBASE_PROJ"
        Write-Ok "Firestore rules deployed"
    } else {
        Write-Warn "infrastructure\firestore.rules not found - skipping"
    }

    Write-Step "Creating GCS bucket: gs://$BUCKET"
    gsutil mb -l $REGION -p $PROJECT_ID "gs://$BUCKET" 2>&1 | Out-Null
    Write-Ok "Bucket ready"

    $corsFile = Join-Path $PSScriptRoot "infrastructure\cors.json"
    if (Test-Path $corsFile) {
        Invoke-Cmd "gsutil cors set `"$corsFile`" gs://$BUCKET"
        Write-Ok "CORS applied to bucket"
    } else {
        Write-Warn "infrastructure\cors.json not found - skipping CORS config"
    }

    Write-Step "Setting 5-year retention lifecycle on bucket"
    $lifecycleContent = '{"rule":[{"action":{"type":"Delete"},"condition":{"age":1825}}]}'
    $lifeTmp = Join-Path $env:TEMP "kyc-lifecycle.json"
    $utf8NoBom = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($lifeTmp, $lifecycleContent, $utf8NoBom)
    Invoke-Cmd "gsutil lifecycle set `"$lifeTmp`" gs://$BUCKET"
    Remove-Item $lifeTmp -Force
    Write-Ok "5-year retention lifecycle set"

    Write-Step "Creating Pub/Sub topics"
    $topics = @(
        "kyc-completed",
        "kyc-docs-requested",
        "kyc-document-uploaded",
        "kyc-verification-updated",
        "kyc-alert"
    )
    foreach ($topic in $topics) {
        gcloud pubsub topics create $topic --project=$PROJECT_ID 2>&1 | Out-Null
        Write-Ok "Topic: $topic"
    }

    Write-Step "Secret Manager - storing API keys"
    Write-Host "  You will be prompted for each API key." -ForegroundColor Yellow
    Write-Host "  Press Enter to skip any key you want to add later." -ForegroundColor Yellow
    Write-Host ""

    function Set-Secret {
        param([string]$Name, [string]$Label)
        $val = Read-Host "  $Label"
        if ([string]::IsNullOrWhiteSpace($val)) {
            Write-Warn "Skipped $Name"
            return
        }
        $tmp = Join-Path $env:TEMP "$Name.tmp"
        [System.IO.File]::WriteAllText($tmp, $val, [System.Text.Encoding]::UTF8)
        $exists = gcloud secrets describe $Name --project=$PROJECT_ID 2>&1
        if ($LASTEXITCODE -eq 0) {
            gcloud secrets versions add $Name --data-file=$tmp --project=$PROJECT_ID | Out-Null
        } else {
            gcloud secrets create $Name --data-file=$tmp `
                --replication-policy=automatic --project=$PROJECT_ID | Out-Null
        }
        Remove-Item $tmp -Force
        Write-Ok "Stored: $Name"
    }

    Set-Secret "SHUFTI_CLIENT_ID"       "Shufti Pro Client ID"
    Set-Secret "SHUFTI_SECRET_KEY"      "Shufti Pro Secret Key"
    Set-Secret "MIDDESK_API_KEY"        "Middesk API Key"
    Set-Secret "CHECKR_API_KEY"         "Checkr API Key"
    Set-Secret "OFAC_API_KEY"           "ComplyAdvantage (OFAC) API Key"
    Set-Secret "VERITAX_API_KEY"        "Veri-Tax API Key"
    Set-Secret "OPENCORPORATES_API_KEY" "OpenCorporates API Key"
    Set-Secret "EXPERIAN_API_KEY"       "Experian Business API Key"
    Set-Secret "FINCEN_API_KEY"         "FinCEN BOI API Key"

    Write-Ok "Infrastructure setup complete"
}

# -------------------------------------------------------------
# BACKEND (FastAPI)
# -------------------------------------------------------------
if ($Target -contains "backend") {

    Write-Host ""
    Write-Host "  == BACKEND API ==" -ForegroundColor Magenta

    $backendDir = Join-Path $PSScriptRoot "backend"
    if (-not (Test-Path $backendDir)) {
        Write-Fail "backend\ directory not found at $backendDir"
        exit 1
    }

    $backendDockerfile = Join-Path $backendDir "Dockerfile"
    if (-not (Test-Path $backendDockerfile)) {
        Write-Step "Generating backend Dockerfile"
        $dockerContent = @"
FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -r requirements.txt
COPY main.py .
RUN adduser --disabled-password --gecos '' --uid 1001 appuser && chown -R appuser /app
USER appuser
ENV PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 CMD curl -f http://localhost:8080/health || exit 1
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "4"]
"@
        [System.IO.File]::WriteAllText($backendDockerfile, $dockerContent, [System.Text.Encoding]::UTF8)
        Write-Ok "Dockerfile created"
    } else {
        Write-Ok "Dockerfile found"
    }

    Write-Step "Building and pushing backend image via Docker"
    Push-Location $backendDir
        Invoke-Cmd "docker build -t $API_IMAGE ."
        Invoke-Cmd "docker push $API_IMAGE"
    Pop-Location
    Write-Ok "Backend image built and pushed: $API_IMAGE"

    Write-Step "Deploying backend API to Cloud Run"
    Invoke-Cmd "gcloud run deploy $API_SERVICE --image=$API_IMAGE --region=$REGION --platform=managed --service-account=$API_SA --no-allow-unauthenticated --min-instances=1 --max-instances=100 --memory=4Gi --cpu=4 --timeout=300 --concurrency=80 --set-env-vars=GCP_PROJECT_ID=$PROJECT_ID,GCP_LOCATION=$REGION --project=$PROJECT_ID"

    $script:API_URL = gcloud run services describe $API_SERVICE `
        --region=$REGION --project=$PROJECT_ID --format="value(status.url)"
    Write-Ok "Backend deployed: $script:API_URL"
}

# -------------------------------------------------------------
# AGENT (Gemini AI)
# -------------------------------------------------------------
if ($Target -contains "agent") {

    Write-Host ""
    Write-Host "  == AI AGENT ==" -ForegroundColor Magenta

    $agentDir = Join-Path $PSScriptRoot "agents"
    if (-not (Test-Path $agentDir)) {
        Write-Fail "agents\ directory not found at $agentDir"
        exit 1
    }

    $agentDockerfile = Join-Path $agentDir "Dockerfile"
    if (-not (Test-Path $agentDockerfile)) {
        Write-Step "Generating agent Dockerfile"
        $agentDockerContent = @"
FROM python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -r requirements.txt
COPY kyc_agent.py .
RUN adduser --disabled-password --gecos '' --uid 1001 appuser && chown -R appuser /app
USER appuser
ENV PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=15s --start-period=20s --retries=3 CMD curl -f http://localhost:8080/health || exit 1
CMD ["python", "kyc_agent.py"]
"@
        [System.IO.File]::WriteAllText($agentDockerfile, $agentDockerContent, [System.Text.Encoding]::UTF8)
        Write-Ok "Agent Dockerfile created"
    } else {
        Write-Ok "Agent Dockerfile found"
    }

    $agentReqs = Join-Path $agentDir "requirements.txt"
    if (-not (Test-Path $agentReqs)) {
        Write-Step "Generating agent requirements.txt"
        $agentReqContent = @"
fastapi==0.115.0
uvicorn[standard]==0.30.6
pydantic==2.7.4
google-cloud-firestore==2.19.0
google-cloud-pubsub==2.23.0
google-cloud-secret-manager==2.20.0
google-auth==2.35.0
vertexai==1.71.0
httpx==0.27.2
structlog==24.4.0
"@
        [System.IO.File]::WriteAllText($agentReqs, $agentReqContent, [System.Text.Encoding]::UTF8)
        Write-Ok "Agent requirements.txt created"
    } else {
        Write-Ok "Agent requirements.txt found"
    }

    Write-Step "Building and pushing agent image via Docker"
    Push-Location $agentDir
        Invoke-Cmd "docker build -t $AGENT_IMAGE ."
        Invoke-Cmd "docker push $AGENT_IMAGE"
    Pop-Location
    Write-Ok "Agent image built and pushed: $AGENT_IMAGE"

    Write-Step "Deploying AI Agent to Cloud Run"
    Invoke-Cmd "gcloud run deploy $API_SERVICE --image=$API_IMAGE --region=$REGION --platform=managed --service-account=$API_SA --allow-unauthenticated --min-instances=1 --max-instances=10 --memory=2Gi --cpu=2 --timeout=300 --concurrency=80 --set-env-vars=GCP_PROJECT_ID=$PROJECT_ID,GCP_LOCATION=$REGION --project=$PROJECT_ID"

    $script:AGENT_URL = gcloud run services describe $AGENT_SERVICE `
        --region=$REGION --project=$PROJECT_ID --format="value(status.url)"
    Write-Ok "Agent deployed: $script:AGENT_URL"

    if ($script:API_URL -or ($Target -contains "backend")) {
        Write-Step "Updating backend with Agent URL"
        Invoke-Cmd "gcloud run services update $API_SERVICE --region=$REGION --update-env-vars=AGENT_SERVICE_URL=$script:AGENT_URL --project=$PROJECT_ID"
        Write-Ok "Backend updated with Agent URL"
    }

    Write-Step "Granting API service account invoke rights on Agent"
    gcloud run services add-iam-policy-binding $AGENT_SERVICE `
        --region=$REGION `
        --member="serviceAccount:$API_SA" `
        --role="roles/run.invoker" `
        --project=$PROJECT_ID | Out-Null
    Write-Ok "Invoke permission granted"
}

# -------------------------------------------------------------
# FRONTEND - standalone index.html, no npm build
# -------------------------------------------------------------
if ($Target -contains "frontend") {

    Write-Host ""
    Write-Host "  == FRONTEND ==" -ForegroundColor Magenta

    $frontendDir = Join-Path $PSScriptRoot "frontend"
    if (-not (Test-Path $frontendDir)) {
        Write-Fail "frontend\ directory not found at $frontendDir"
        exit 1
    }

    $indexFile = Join-Path $frontendDir "index.html"
    if (-not (Test-Path $indexFile)) {
        Write-Fail "frontend\index.html not found. This file is required."
        exit 1
    }
    Write-Ok "frontend\index.html found"

    $firebaseJson = Join-Path $PSScriptRoot "firebase.json"
    if (Test-Path $firebaseJson) {
        Write-Ok "firebase.json already exists - using existing file"
        Write-Warn "Ensure public is set to frontend in firebase.json"
    } else {
        Write-Step "Generating firebase.json"
        $fbJson = @"
{
  "hosting": {
    "public": "frontend",
    "ignore": [
      "firebase.json",
      "**/.*",
      "**/node_modules/**",
      "**/src/**"
    ],
    "rewrites": [
      { "source": "/api/**", "run": { "serviceId": "$API_SERVICE", "region": "$REGION" } },
      { "source": "**", "destination": "/index.html" }
    ],
    "headers": [
      {
        "source": "**",
        "headers": [
          { "key": "X-Frame-Options", "value": "DENY" },
          { "key": "X-Content-Type-Options", "value": "nosniff" },
          { "key": "Strict-Transport-Security", "value": "max-age=31536000; includeSubDomains" }
        ]
      }
    ]
  }
}
"@
        [System.IO.File]::WriteAllText($firebaseJson, $fbJson, [System.Text.Encoding]::UTF8)
        Write-Ok "firebase.json created"
    }

    Write-Step "Deploying frontend to Firebase Hosting"
    Invoke-Cmd "firebase deploy --only hosting --project=$FIREBASE_PROJ"
    Write-Ok "Frontend deployed to Firebase Hosting"
}

# -------------------------------------------------------------
# DONE
# -------------------------------------------------------------
Write-Host ""
Write-Host "  ================================================" -ForegroundColor Green
Write-Host "  Deployment Complete" -ForegroundColor Green
Write-Host "  ================================================" -ForegroundColor Green
Write-Host ""

if ($script:API_URL)   { Write-Host "  API     : $script:API_URL" -ForegroundColor Cyan }
if ($script:AGENT_URL) { Write-Host "  Agent   : $script:AGENT_URL" -ForegroundColor Cyan }
if ($Target -contains "frontend") {
    Write-Host "  Frontend: https://$FIREBASE_PROJ.web.app" -ForegroundColor Cyan
}
Write-Host "  Console : https://console.cloud.google.com/run?project=$PROJECT_ID" -ForegroundColor Cyan
Write-Host ""