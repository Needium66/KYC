"""
KYC — Backend API Server
================================
FastAPI on Cloud Run | Python 3.12
Handles: KYC submissions, document uploads, webhooks, compliance reports
"""

import os, json, uuid, hashlib, hmac
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any
from enum import Enum

from fastapi import FastAPI, HTTPException, Depends, BackgroundTasks, Request, UploadFile, File, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field, validator

import firebase_admin
from firebase_admin import credentials, auth as firebase_auth, firestore as fs_admin
from google.cloud import firestore, storage, pubsub_v1, secretmanager
from google.cloud.firestore import SERVER_TIMESTAMP

import uvicorn
import structlog

# SendGrid + Twilio — imported lazily inside notification functions
# to avoid startup failures if packages not installed

# ── Logging ──────────────────────────────────────────────────────────────────
log = structlog.get_logger()

# ── Firebase Admin init ───────────────────────────────────────────────────────
if not firebase_admin._apps:
    cred = credentials.ApplicationDefault()
    firebase_admin.initialize_app(cred, {"projectId": "${GCP_PROJECT_ID}"})

db: firestore.Client = fs_admin.client()
gcs_client = storage.Client()
publisher = pubsub_v1.PublisherClient()

PROJECT_ID  = "${GCP_PROJECT_ID}"
BUCKET_NAME = f"{PROJECT_ID}-kyc-documents"
FRONTEND_URL = "${FRONTEND_URL}"  # e.g. https://kyc.jpdimon.co

# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(
    title="KYC API",
    version="1.0.0",
    description="Production KYC Platform API — Autonomous AI-Powered",
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://*$project_id.web.app",
        "https://*$firebase_project_id.firebaseapp.com",
        "http://localhost:3000",
        "http://localhost:8080",
        "https://www.abc.co",
        "https://www.abc.co",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

security = HTTPBearer()

# ── Auth ──────────────────────────────────────────────────────────────────────
async def get_current_user(creds: HTTPAuthorizationCredentials = Depends(security)) -> Dict:
    """Verify Firebase ID token and return user claims."""
    try:
        decoded = firebase_auth.verify_id_token(creds.credentials, check_revoked=False)
        return decoded
    except firebase_auth.ExpiredIdTokenError:
        raise HTTPException(status_code=401, detail="Token expired")
    except firebase_auth.InvalidIdTokenError as e:
        log.error("Invalid token", error=str(e))
        raise HTTPException(status_code=401, detail=f"Invalid token: {str(e)}")
    except Exception as e:
        log.error("Auth error", error=str(e))
        raise HTTPException(status_code=401, detail=f"Authentication failed: {str(e)}")

async def require_admin(user: Dict = Depends(get_current_user)) -> Dict:
    if not user.get("admin"):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user

# ── Notification System ───────────────────────────────────────────────────────

# Status display config — used in both email and SMS
_STATUS_CONFIG = {
    "PENDING": {
        "label":   "Application Received",
        "color":   "#c9a84c",
        "emoji":   "📋",
        "message": "Your KYC application has been received and the AI agent has begun processing.",
        "action":  "We will notify you as verifications complete.",
    },
    "IN_PROGRESS": {
        "label":   "Verification In Progress",
        "color":   "#2d3f5e",
        "emoji":   "⏳",
        "message": "Your KYC application is currently being verified by our AI agent.",
        "action":  "This typically takes 5-15 minutes. We will notify you when complete.",
    },
    "APPROVED": {
        "label":   "Application Approved",
        "color":   "#1a6b3e",
        "emoji":   "✅",
        "message": "Congratulations! Your KYC application has been approved.",
        "action":  "You now have full access. No further action required.",
    },
    "REJECTED": {
        "label":   "Application Rejected",
        "color":   "#7a1a1a",
        "emoji":   "❌",
        "message": "Unfortunately your KYC application has been rejected.",
        "action":  "Please contact our compliance team for more information.",
    },
    "NEEDS_REVIEW": {
        "label":   "Manual Review Required",
        "color":   "#8c5a00",
        "emoji":   "🔍",
        "message": "Your KYC application requires additional manual review by our compliance team.",
        "action":  "A compliance officer will review your application within 1-2 business days.",
    },
    "EDD_REQUIRED": {
        "label":   "Enhanced Due Diligence Required",
        "color":   "#6b33a8",
        "emoji":   "📄",
        "message": "Your application requires Enhanced Due Diligence (EDD) review.",
        "action":  "Please log in to upload the required documents to proceed.",
    },
}

def _get_secret_safe(secret_id: str) -> Optional[str]:
    """Fetch a secret from Secret Manager, returning None if not found."""
    try:
        client = secretmanager.SecretManagerServiceClient()
        name   = f"projects/{PROJECT_ID}/secrets/{secret_id}/versions/latest"
        resp   = client.access_secret_version(request={"name": name})
        return resp.payload.data.decode("UTF-8").strip()
    except Exception as e:
        log.warning(f"Secret {secret_id} not available", error=str(e))
        return None

async def _send_email_notification(
    to_email: str,
    to_name:  str,
    kyc_id:   str,
    status:   str,
    reason:   Optional[str] = None,
):
    """Send KYC status email via SendGrid."""
    try:
        from sendgrid import SendGridAPIClient
        from sendgrid.helpers.mail import Mail, Email, To, Content, HtmlContent

        api_key    = _get_secret_safe("SENDGRID_API_KEY")
        from_email = _get_secret_safe("SENDGRID_FROM_EMAIL") or "kyc@abc.com"

        if not api_key:
            log.warning("SendGrid API key not configured — skipping email")
            return

        cfg     = _STATUS_CONFIG.get(status, _STATUS_CONFIG["PENDING"])
        subject = f"KYC — {cfg['label']} [{kyc_id}]"

        reason_block = f"""
        <tr>
          <td style="padding:12px 20px;background:#fff8f0;border-left:3px solid #c9a84c;border-radius:4px;font-size:13px;color:#555;">
            <strong>Note:</strong> {reason}
          </td>
        </tr>""" if reason else ""

        html = f"""
<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"/></head>
<body style="margin:0;padding:0;background:#f7f5f0;font-family:'Helvetica Neue',Arial,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0">
    <tr>
      <td align="center" style="padding:40px 20px;">
        <table width="600" cellpadding="0" cellspacing="0" style="background:#fff;border-radius:12px;overflow:hidden;box-shadow:0 4px 24px rgba(0,0,0,0.08);">

          <!-- Header -->
          <tr>
            <td style="background:#1a2235;padding:28px 32px;">
              <span style="font-family:Georgia,serif;font-size:22px;color:#fff;font-weight:bold;">
                JP<span style="color:#c9a84c;">Dimon</span>KYC
              </span>
              <span style="float:right;font-size:11px;color:rgba(255,255,255,0.4);font-family:monospace;margin-top:4px;">
                AUTONOMOUS KYC PLATFORM
              </span>
            </td>
          </tr>

          <!-- Status Banner -->
          <tr>
            <td style="background:{cfg['color']};padding:20px 32px;text-align:center;">
              <div style="font-size:32px;margin-bottom:8px;">{cfg['emoji']}</div>
              <div style="font-size:18px;font-weight:700;color:#fff;">{cfg['label']}</div>
            </td>
          </tr>

          <!-- Body -->
          <tr>
            <td style="padding:32px;">
              <table width="100%" cellpadding="0" cellspacing="0">
                <tr>
                  <td style="font-size:15px;color:#0a0d14;padding-bottom:16px;">
                    Hello {to_name},
                  </td>
                </tr>
                <tr>
                  <td style="font-size:14px;color:#444;line-height:1.6;padding-bottom:16px;">
                    {cfg['message']}
                  </td>
                </tr>

                <!-- KYC ID Box -->
                <tr>
                  <td style="background:#f7f5f0;border:1px solid #e8e4dc;border-radius:8px;padding:16px 20px;margin-bottom:16px;">
                    <div style="font-size:11px;color:#999;font-family:monospace;letter-spacing:1px;text-transform:uppercase;margin-bottom:6px;">
                      KYC Reference ID
                    </div>
                    <div style="font-size:18px;font-weight:700;color:#1a2235;font-family:monospace;">
                      {kyc_id}
                    </div>
                  </td>
                </tr>

                {reason_block}

                <!-- Action -->
                <tr>
                  <td style="font-size:13px;color:#666;padding-top:16px;padding-bottom:24px;line-height:1.6;">
                    {cfg['action']}
                  </td>
                </tr>

                <!-- CTA Button -->
                <tr>
                  <td align="center" style="padding-bottom:24px;">
                    <a href="{FRONTEND_URL}" 
                       style="background:#1a2235;color:#fff;text-decoration:none;padding:12px 32px;border-radius:8px;font-size:14px;font-weight:700;display:inline-block;">
                      View Application Status
                    </a>
                  </td>
                </tr>

              </table>
            </td>
          </tr>

          <!-- Footer -->
          <tr>
            <td style="background:#f7f5f0;padding:20px 32px;border-top:1px solid #e8e4dc;">
              <p style="font-size:11px;color:#999;margin:0;line-height:1.6;">
                This is an automated notification from JPDimonKYC. 
                Please do not reply to this email.<br/>
                &copy; {datetime.now(timezone.utc).year} JPDimonKYC — Powered by Google Gemini
              </p>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

        message = Mail(
            from_email=Email(from_email, "JPDimonKYC"),
            to_emails=To(to_email, to_name),
            subject=subject,
            html_content=HtmlContent(html),
        )

        sg  = SendGridAPIClient(api_key)
        res = sg.send(message)
        log.info("Email sent", kyc_id=kyc_id, status=status, to=to_email, http_status=res.status_code)

    except Exception as e:
        log.error("Email notification failed", kyc_id=kyc_id, error=str(e))


async def _send_sms_notification(
    to_phone: str,
    kyc_id:   str,
    status:   str,
    reason:   Optional[str] = None,
):
    """Send KYC status SMS via Twilio."""
    try:
        from twilio.rest import Client as TwilioClient

        account_sid = _get_secret_safe("TWILIO_ACCOUNT_SID")
        auth_token  = _get_secret_safe("TWILIO_AUTH_TOKEN")
        from_number = _get_secret_safe("TWILIO_FROM_NUMBER")

        if not all([account_sid, auth_token, from_number]):
            log.warning("Twilio credentials not fully configured — skipping SMS")
            return

        cfg  = _STATUS_CONFIG.get(status, _STATUS_CONFIG["PENDING"])
        body = (
            f"JPDimonKYC Update\n"
            f"{cfg['emoji']} {cfg['label']}\n"
            f"Ref: {kyc_id}\n"
            f"{cfg['message']}\n"
            f"{FRONTEND_URL}"
        )
        if reason:
            body = body.replace(cfg['message'], f"{cfg['message']} Note: {reason}")

        client  = TwilioClient(account_sid, auth_token)
        message = client.messages.create(
            body=body,
            from_=from_number,
            to=to_phone,
        )
        log.info("SMS sent", kyc_id=kyc_id, status=status, to=to_phone, sid=message.sid)

    except Exception as e:
        log.error("SMS notification failed", kyc_id=kyc_id, error=str(e))


async def _notify_kyc_status_change(
    kyc_id:    str,
    status:    str,
    reason:    Optional[str] = None,
    email:     Optional[str] = None,
    phone:     Optional[str] = None,
    full_name: Optional[str] = None,
):
    """
    Central notification dispatcher — sends both email and SMS for any KYC status change.
    Called from every place in the codebase that updates KYC status.
    Silently skips if contact info not available.
    """
    name = full_name or "Valued Customer"

    # If contact info not passed in, try to load from the KYC session
    if not email and not phone:
        try:
            doc = db.collection("kyc_sessions").document(kyc_id).get()
            if doc.exists:
                data     = doc.to_dict()
                applicant = data.get("applicant") or data.get("business") or {}
                email    = email or applicant.get("email") or applicant.get("business_email")
                phone    = phone or applicant.get("phone") or applicant.get("business_phone")
                if not full_name:
                    fname = applicant.get("first_name") or applicant.get("business_name", "")
                    lname = applicant.get("last_name", "")
                    name  = f"{fname} {lname}".strip() or "Valued Customer"
        except Exception as e:
            log.warning("Could not load contact info for notification", kyc_id=kyc_id, error=str(e))

    # Send email and SMS concurrently
    import asyncio
    tasks = []
    if email:
        tasks.append(_send_email_notification(email, name, kyc_id, status, reason))
    if phone:
        tasks.append(_send_sms_notification(phone, kyc_id, status, reason))

    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
        log.info("Notifications dispatched", kyc_id=kyc_id, status=status,
                 email=bool(email), sms=bool(phone))

# ── Enums & Models ────────────────────────────────────────────────────────────
class KYCType(str, Enum):
    PERSONAL   = "PERSONAL"
    BUSINESS   = "BUSINESS"
    TRUST      = "TRUST"
    NON_PROFIT = "NON_PROFIT"

class EntityType(str, Enum):
    LLC         = "LLC"
    CORP        = "CORP"
    PARTNERSHIP = "PARTNERSHIP"
    SOLE_PROP   = "SOLE_PROP"
    TRUST       = "TRUST"
    NON_PROFIT  = "NON_PROFIT"

class PersonalKYCPayload(BaseModel):
    first_name:     str = Field(..., min_length=1, max_length=100)
    last_name:      str = Field(..., min_length=1, max_length=100)
    email:          EmailStr
    phone:          str
    dob:            str  # YYYY-MM-DD
    ssn_last4:      Optional[str] = Field(None, min_length=4, max_length=4)
    address_line1:  str
    address_line2:  Optional[str]
    city:           str
    state:          str = Field(..., min_length=2, max_length=2)
    zip_code:       str
    country:        str = "US"
    citizenship:    str = "US"
    account_type:   str  # e.g. "checking", "savings"
    anticipated_monthly_transactions: Optional[float]
    source_of_funds: Optional[str]
    is_pep:         bool = False

class BeneficialOwner(BaseModel):
    first_name:   str
    last_name:    str
    dob:          str
    ssn_last4:    Optional[str]
    ownership_pct: float = Field(..., ge=0, le=100)
    title:        str
    address:      str
    is_control_person: bool = False

class BusinessKYCPayload(BaseModel):
    business_name:        str
    dba_name:             Optional[str] = None
    entity_type:          EntityType
    state_of_formation:   str = Field(..., min_length=2, max_length=2)
    formation_date:       str
    ein:                  str
    business_address:     str
    business_city:        str
    business_state:       str
    business_zip:         str
    business_phone:       str
    business_email:       EmailStr
    website:              Optional[str] = None
    naics_code:           Optional[str] = None
    industry:             str
    annual_revenue:       Optional[float] = None
    num_employees:        Optional[int] = None
    monthly_transactions: Optional[float] = None
    purpose_of_account:   str
    beneficial_owners:    List[BeneficialOwner]
    is_money_services_business:   bool = False
    is_cannabis_related:          bool = False
    is_crypto_related:            bool = False
    has_international_operations: bool = False

class ChatMessage(BaseModel):
    kyc_id: str
    message: str
    session_history: Optional[List[Dict]] = []

class DocumentUploadResponse(BaseModel):
    upload_url: str
    document_id: str
    expires_at: str

# ── KYC Submission Endpoints ──────────────────────────────────────────────────
@app.post("/api/v1/kyc/personal", response_model=Dict)
async def submit_personal_kyc(
    payload: PersonalKYCPayload,
    bg: BackgroundTasks,
    user: Dict = Depends(get_current_user),
):
    """Submit personal KYC application. Triggers autonomous AI agent processing."""
    kyc_id = f"PRS-{uuid.uuid4().hex[:12].upper()}"

    session_data = {
        "kyc_id":      kyc_id,
        "kyc_type":    KYCType.PERSONAL,
        "user_uid":    user["uid"],
        "status":      "PENDING",
        "applicant":   payload.dict(),
        "created_at":  SERVER_TIMESTAMP,
        "updated_at":  SERVER_TIMESTAMP,
        "reviewed_by": None,
        "risk_score":  None,
        "verifications": {},
        "documents":   [],
        "audit_trail": [
            {"action": "APPLICATION_SUBMITTED", "timestamp": datetime.now(timezone.utc).isoformat(), "actor": user["uid"]}
        ],
    }

    db.collection("kyc_sessions").document(kyc_id).set(session_data)

    # Trigger AI agent and send submission confirmation notification
    bg.add_task(_trigger_agent, kyc_id, payload.dict())
    bg.add_task(
        _notify_kyc_status_change,
        kyc_id, "PENDING", None,
        payload.email,
        payload.phone,
        f"{payload.first_name} {payload.last_name}",
    )

    log.info("Personal KYC submitted", kyc_id=kyc_id, user=user["uid"])
    return {"kyc_id": kyc_id, "status": "PENDING", "message": "KYC application submitted. AI agent processing initiated."}


@app.post("/api/v1/kyc/business", response_model=Dict)
async def submit_business_kyc(
    payload: BusinessKYCPayload,
    bg: BackgroundTasks,
    user: Dict = Depends(get_current_user),
):
    """Submit business KYC. Most complex flow — triggers full agent pipeline."""
    kyc_id = f"BIZ-{uuid.uuid4().hex[:12].upper()}"

    # Validate beneficial owners sum to ≤ 100%
    total_ownership = sum(o.ownership_pct for o in payload.beneficial_owners)
    if total_ownership > 100:
        raise HTTPException(status_code=400, detail="Beneficial owner ownership percentages exceed 100%")

    session_data = {
        "kyc_id":       kyc_id,
        "kyc_type":     KYCType.BUSINESS,
        "user_uid":     user["uid"],
        "status":       "PENDING",
        "business":     payload.dict(),
        "created_at":   SERVER_TIMESTAMP,
        "updated_at":   SERVER_TIMESTAMP,
        "risk_score":   None,
        "verifications": {},
        "documents":    [],
        "audit_trail": [
            {"action": "BUSINESS_KYC_SUBMITTED", "timestamp": datetime.now(timezone.utc).isoformat(), "actor": user["uid"]}
        ],
        "high_risk_flags": {
            "msb":           payload.is_money_services_business,
            "cannabis":      payload.is_cannabis_related,
            "crypto":        payload.is_crypto_related,
            "international": payload.has_international_operations,
        },
    }

    db.collection("kyc_sessions").document(kyc_id).set(session_data)
    bg.add_task(_trigger_agent, kyc_id, payload.dict())
    bg.add_task(
        _notify_kyc_status_change,
        kyc_id, "PENDING", None,
        payload.business_email,
        payload.business_phone,
        payload.business_name,
    )

    log.info("Business KYC submitted", kyc_id=kyc_id, entity=payload.business_name)
    return {"kyc_id": kyc_id, "status": "PENDING", "message": "Business KYC submitted. AI agent processing initiated."}


# ── Document Management ───────────────────────────────────────────────────────
@app.post("/api/v1/kyc/{kyc_id}/documents/upload-url")
async def get_upload_url(
    kyc_id: str,
    doc_type: str,
    content_type: str = "image/jpeg",
    user: Dict = Depends(get_current_user),
):
    """Generate a signed GCS URL for secure document upload."""
    _verify_kyc_ownership(kyc_id, user["uid"])

    doc_id = f"{kyc_id}-{doc_type}-{uuid.uuid4().hex[:8]}"
    blob_path = f"kyc/{kyc_id}/documents/{doc_id}"

    bucket = gcs_client.bucket(BUCKET_NAME)
    blob = bucket.blob(blob_path)

    signed_url = blob.generate_signed_url(
        version="v4",
        expiration=timedelta(minutes=15),
        method="PUT",
        content_type=content_type,
        headers={"x-goog-meta-kyc-id": kyc_id, "x-goog-meta-doc-type": doc_type},
    )

    expires = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()

    # Register document in Firestore
    db.collection("kyc_sessions").document(kyc_id).update({
        "documents": firestore.ArrayUnion([{
            "doc_id": doc_id,
            "doc_type": doc_type,
            "blob_path": blob_path,
            "status": "AWAITING_UPLOAD",
            "uploaded_at": None,
        }])
    })

    return {"upload_url": signed_url, "document_id": doc_id, "expires_at": expires}


@app.post("/api/v1/kyc/{kyc_id}/documents/{doc_id}/confirm")
async def confirm_document_upload(
    kyc_id: str,
    doc_id: str,
    user: Dict = Depends(get_current_user),
):
    """Confirm document uploaded and trigger AI document analysis."""
    _verify_kyc_ownership(kyc_id, user["uid"])

    # Mark document as uploaded
    session = db.collection("kyc_sessions").document(kyc_id).get().to_dict()
    docs = session.get("documents", [])
    for doc in docs:
        if doc["doc_id"] == doc_id:
            doc["status"] = "UPLOADED"
            doc["uploaded_at"] = datetime.now(timezone.utc).isoformat()

    db.collection("kyc_sessions").document(kyc_id).update({"documents": docs})

    # Trigger document AI analysis
    _publish("kyc-document-uploaded", {"kyc_id": kyc_id, "doc_id": doc_id})

    return {"message": "Document confirmed", "doc_id": doc_id}


# ── KYC Status & Query ────────────────────────────────────────────────────────
@app.get("/api/v1/kyc/{kyc_id}/status")
async def get_kyc_status(kyc_id: str, user: Dict = Depends(get_current_user)):
    """Get current KYC status with full verification breakdown."""
    _verify_kyc_ownership(kyc_id, user["uid"])
    doc = db.collection("kyc_sessions").document(kyc_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="KYC session not found")

    data = doc.to_dict()
    return {
        "kyc_id":          kyc_id,
        "status":          data.get("status"),
        "risk_score":      data.get("risk_score"),
        "verifications":   data.get("verifications", {}),
        "pending_documents": data.get("pending_documents", []),
        "updated_at":      data.get("updated_at"),
    }


@app.get("/api/v1/kyc/my-applications")
async def list_my_applications(user: Dict = Depends(get_current_user)):
    """List all KYC applications for the authenticated user."""
    sessions = (
        db.collection("kyc_sessions")
        .where("user_uid", "==", user["uid"])
        .order_by("created_at", direction=firestore.Query.DESCENDING)
        .limit(20)
        .stream()
    )
    return [{"kyc_id": s.id, **{k: v for k, v in s.to_dict().items() if k not in ["applicant", "business"]}}
            for s in sessions]


# ── AI Chat Interface ─────────────────────────────────────────────────────────
@app.post("/api/v1/kyc/chat")
async def kyc_chat(msg: ChatMessage, user: Dict = Depends(get_current_user)):
    """
    Chat with the JPDimonKYC AI agent for KYC guidance.
    Calls Gemini via Vertex AI.
    """
    import vertexai
    from vertexai.generative_models import GenerativeModel, Content, Part

    vertexai.init(project=PROJECT_ID, location="us-central1")
    model = GenerativeModel("gemini-2.0-flash-001")

    # Load KYC context
    kyc_context = ""
    if msg.kyc_id:
        doc = db.collection("kyc_sessions").document(msg.kyc_id).get()
        if doc.exists:
            d = doc.to_dict()
            kyc_context = f"Current KYC Status: {d.get('status')} | Risk Score: {d.get('risk_score')} | Type: {d.get('kyc_type')}"

    system = f"""You are the JPDimonKYC AI assistant, helping customers through the KYC process.
Be helpful, professional, and clear. Explain what documents are needed and why.
{f'Context: {kyc_context}' if kyc_context else ''}
Do not share sensitive verification details. Direct customers to upload documents through the portal."""

    history = [
        Content(role=m["role"], parts=[Part.from_text(m["content"])])
        for m in (msg.session_history or [])
    ]

    chat = model.start_chat(history=history)
    response = chat.send_message(msg.message)
    reply = response.text

    return {"reply": reply, "kyc_id": msg.kyc_id}


# ── Webhooks ──────────────────────────────────────────────────────────────────
@app.post("/webhooks/shufti/{kyc_id}")
async def shufti_webhook(kyc_id: str, request: Request):
    """Receive Shufti Pro identity verification callback."""
    body = await request.json()
    event = body.get("event")
    ref = body.get("reference")

    status_map = {
        "verification.accepted": "IDENTITY_VERIFIED",
        "verification.declined": "IDENTITY_REJECTED",
        "request.pending":       "IDENTITY_PENDING",
    }

    db.collection("kyc_sessions").document(kyc_id).update({
        f"verifications.identity": {
            "status": status_map.get(event, "UNKNOWN"),
            "provider": "shufti_pro",
            "reference": ref,
            "raw": body,
            "updated_at": SERVER_TIMESTAMP,
        }
    })
    _publish("kyc-verification-updated", {"kyc_id": kyc_id, "step": "identity", "event": event})
    return {"received": True}


@app.post("/webhooks/middesk/{kyc_id}")
async def middesk_webhook(kyc_id: str, request: Request, x_middesk_signature: str = Header(None)):
    """Receive Middesk business verification webhook."""
    body = await request.body()
    _verify_middesk_signature(body, x_middesk_signature)
    data = json.loads(body)

    db.collection("kyc_sessions").document(kyc_id).update({
        "verifications.business": {
            "status": data.get("status"),
            "provider": "middesk",
            "business_id": data.get("id"),
            "raw": data,
            "updated_at": SERVER_TIMESTAMP,
        }
    })
    return {"received": True}


@app.post("/webhooks/checkr/{kyc_id}")
async def checkr_webhook(kyc_id: str, request: Request):
    """Receive Checkr background check webhook."""
    data = await request.json()
    db.collection("kyc_sessions").document(kyc_id).update({
        "verifications.background_check": {
            "status": data.get("status"),
            "provider": "checkr",
            "report_id": data.get("id"),
            "raw": data,
            "updated_at": SERVER_TIMESTAMP,
        }
    })
    return {"received": True}


# ── Admin Endpoints ───────────────────────────────────────────────────────────
@app.get("/api/v1/admin/applications")
async def admin_list_applications(
    status: Optional[str] = None,
    limit: int = 50,
    admin: Dict = Depends(require_admin),
):
    """Admin view of all KYC applications."""
    q = db.collection("kyc_sessions").order_by("created_at", direction=firestore.Query.DESCENDING)
    if status:
        q = q.where("status", "==", status)
    sessions = q.limit(limit).stream()
    return [{"kyc_id": s.id, **{k: v for k, v in s.to_dict().items()}} for s in sessions]


@app.post("/api/v1/admin/kyc/{kyc_id}/override-status")
async def admin_override_status(
    kyc_id: str,
    status: str,
    reason: str,
    bg: BackgroundTasks,
    admin: Dict = Depends(require_admin),
):
    """Manual admin override for KYC status."""
    db.collection("kyc_sessions").document(kyc_id).update({
        "status": status,
        "status_reason": reason,
        "reviewed_by": admin["uid"],
        "manually_reviewed": True,
        "updated_at": SERVER_TIMESTAMP,
    })
    _add_audit_trail(kyc_id, "ADMIN_STATUS_OVERRIDE", admin["uid"], {"status": status, "reason": reason})

    # Notify applicant of status change
    bg.add_task(_notify_kyc_status_change, kyc_id, status, reason)

    return {"success": True, "kyc_id": kyc_id, "new_status": status}


@app.get("/api/v1/admin/compliance/sar-candidates")
async def get_sar_candidates(admin: Dict = Depends(require_admin)):
    """List applications flagged for Suspicious Activity Reports."""
    sessions = (
        db.collection("kyc_sessions")
        .where("risk_score", ">=", 75)
        .where("status", "in", ["NEEDS_REVIEW", "EDD_REQUIRED"])
        .stream()
    )
    return [{"kyc_id": s.id, **s.to_dict()} for s in sessions]


# ── Helpers ───────────────────────────────────────────────────────────────────
def _verify_kyc_ownership(kyc_id: str, user_uid: str):
    doc = db.collection("kyc_sessions").document(kyc_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="KYC not found")
    if doc.to_dict().get("user_uid") != user_uid:
        raise HTTPException(status_code=403, detail="Forbidden")

def _publish(topic: str, data: Dict):
    topic_path = publisher.topic_path(PROJECT_ID, topic)
    publisher.publish(topic_path, json.dumps(data).encode())

def _verify_middesk_signature(body: bytes, signature: str):
    secret = os.environ.get("MIDDESK_WEBHOOK_SECRET", "")
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature or ""):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

def _add_audit_trail(kyc_id: str, action: str, actor: str, details: Dict = None):
    db.collection("kyc_sessions").document(kyc_id).update({
        "audit_trail": firestore.ArrayUnion([{
            "action": action,
            "actor": actor,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "details": details or {},
        }])
    })

async def _trigger_agent(kyc_id: str, data: Dict):
    """Call the KYC agent service via Cloud Run."""
    import httpx
    agent_url = os.environ.get("AGENT_SERVICE_URL", "https://kyc-agent-abc.run.app")
    async with httpx.AsyncClient(timeout=300) as client:
        try:
            await client.post(f"{agent_url}/process-kyc", json={"kyc_id": kyc_id, "applicant_data": data})
        except Exception as e:
            log.error("Agent trigger failed", error=str(e), kyc_id=kyc_id)
            db.collection("kyc_sessions").document(kyc_id).update({
                "status": "NEEDS_REVIEW",
                "status_reason": "Agent processing failed, manual review required",
            })
            # Notify applicant that manual review is needed
            await _notify_kyc_status_change(
                kyc_id, "NEEDS_REVIEW",
                "Our AI agent encountered an issue. A compliance officer will review your application manually."
            )


@app.post("/api/v1/kyc/{kyc_id}/notify")
async def trigger_notification(
    kyc_id: str,
    status: str,
    bg: BackgroundTasks,
    reason: Optional[str] = None,
    admin: Dict = Depends(require_admin),
):
    """
    Admin endpoint to manually trigger a notification for any KYC status.
    Useful for testing notifications or re-sending after a failure.
    """
    bg.add_task(_notify_kyc_status_change, kyc_id, status, reason)
    return {"success": True, "kyc_id": kyc_id, "notification_triggered": status}


# ── Health / Metrics ──────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    return {"status": "healthy", "service": "jpdimonkyc-api", "version": "1.0.0"}

@app.get("/metrics/summary")
async def metrics(admin: Dict = Depends(require_admin)):
    statuses = ["PENDING", "IN_PROGRESS", "APPROVED", "REJECTED", "NEEDS_REVIEW", "EDD_REQUIRED"]
    counts = {}
    for s in statuses:
        q = db.collection("kyc_sessions").where("status", "==", s).count()
        counts[s] = q.get()[0][0].value
    return {"counts": counts, "generated_at": datetime.now(timezone.utc).isoformat()}


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), reload=False)