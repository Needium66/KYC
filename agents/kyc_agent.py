"""
KYC - Gemini-Powered KYC AI Agent
=========================================
Autonomous KYC orchestration agent using Google Gemini + Cloud Run
Handles: Identity Verification, Business Verification, Risk Scoring,
         Regulatory Checks, AML/Sanctions Screening
"""

import os
import json
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List
from enum import Enum

import vertexai
from vertexai.generative_models import GenerativeModel, Tool, FunctionDeclaration
import httpx
from google.cloud import firestore, secretmanager, pubsub_v1
from google.cloud import storage as gcs

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("KYC.Agent")

# ── Project Config ───────────────────────────────────────────────────────────
PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "$project_id")
LOCATION   = os.environ.get("GCP_LOCATION", "us-central1")
MODEL      = "gemini-2.0-flash-001"

# Real Cloud Run backend URL for webhooks
BACKEND_URL = f"https://{PROJECT_ID}.{LOCATION}.run.app"

# ── KYC Status Enum ──────────────────────────────────────────────────────────
class KYCStatus(str, Enum):
    PENDING      = "PENDING"
    IN_PROGRESS  = "IN_PROGRESS"
    APPROVED     = "APPROVED"
    REJECTED     = "REJECTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    EDD_REQUIRED = "EDD_REQUIRED"

class KYCType(str, Enum):
    PERSONAL   = "PERSONAL"
    BUSINESS   = "BUSINESS"
    TRUST      = "TRUST"
    NON_PROFIT = "NON_PROFIT"

# ── Secret Manager Helper ────────────────────────────────────────────────────
def get_secret(secret_id: str) -> str:
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{PROJECT_ID}/secrets/{secret_id}/versions/latest"
    resp = client.access_secret_version(request={"name": name})
    return resp.payload.data.decode("UTF-8")

# ── Third-Party Integration Clients ─────────────────────────────────────────
class VerificationClients:
    """Manages API clients for all external verification services."""

    def __init__(self):
        self.http = httpx.AsyncClient(timeout=30.0)

    # --- Middesk: Business Verification ---
    async def verify_business_middesk(self, payload: Dict) -> Dict:
        """
        Verify business entity via Middesk API.
        Checks: Secretary of State filings, business registrations, UCC liens.
        """
        api_key = get_secret("MIDDESK_API_KEY")
        resp = await self.http.post(
            "https://api.middesk.com/v1/businesses",
            json={
                "name": payload["business_name"],
                "ein":  payload.get("ein"),
                "addresses": [{"full_address": payload["business_address"]}],
                "formation": {
                    "state":       payload.get("state_of_formation"),
                    "entity_type": payload.get("entity_type"),
                },
            },
            headers={"Authorization": f"Bearer {api_key}"},
        )
        resp.raise_for_status()
        return resp.json()

    # --- Checkr: Individual Background Checks ---
    async def run_background_check_checkr(self, payload: Dict) -> Dict:
        """
        Run individual background check via Checkr.
        Checks: Criminal records, sex offender registry, global watchlists.
        """
        api_key = get_secret("CHECKR_API_KEY")
        cand = await self.http.post(
            "https://api.checkr.com/v1/candidates",
            json={
                "first_name": payload["first_name"],
                "last_name":  payload["last_name"],
                "email":      payload["email"],
                "ssn":        payload.get("ssn_last4"),
            },
            auth=(api_key, ""),
        )
        cand.raise_for_status()
        candidate_id = cand.json()["id"]

        report = await self.http.post(
            "https://api.checkr.com/v1/reports",
            json={"package": "tasker_pro", "candidate_id": candidate_id},
            auth=(api_key, ""),
        )
        report.raise_for_status()
        return report.json()

    # --- Shufti Pro: Document & Biometric Verification ---
    async def verify_identity_shufti(self, payload: Dict) -> Dict:
        """
        Verify identity documents and biometrics via Shufti Pro.
        Supports: Passport, Driver's License, National ID + Face Match.
        FIX: callback_url now points to real Cloud Run backend URL.
        """
        client_id  = get_secret("SHUFTI_CLIENT_ID")
        secret_key = get_secret("SHUFTI_SECRET_KEY")
        resp = await self.http.post(
            "https://api.shuftipro.com/",
            json={
                "reference":    payload["kyc_id"],
                "country":      "US",
                "language":     "EN",
                "email":        payload["email"],
                "callback_url": f"{BACKEND_URL}/webhooks/shufti/{payload['kyc_id']}",
                "document": {
                    "supported_types": ["passport", "id_card", "driving_license"],
                    "name": {
                        "first_name": payload["first_name"],
                        "last_name":  payload["last_name"],
                    },
                    "dob":             payload.get("dob"),
                    "document_number": {"not_required": False},
                    "expiry_date":     {"not_required": False},
                },
                "face": {"proof": payload.get("selfie_base64")},
                "background_checks": {"name": "", "dob": ""},
            },
            auth=(client_id, secret_key),
        )
        resp.raise_for_status()
        return resp.json()

    # --- OFAC / Sanctions Screening ---
    async def screen_ofac(self, name: str, dob: Optional[str] = None, country: str = "US") -> Dict:
        """
        Screen against OFAC SDN list, EU, UN sanctions via ComplyAdvantage.
        """
        api_key = get_secret("OFAC_API_KEY")
        resp = await self.http.post(
            "https://api.complyadvantage.com/searches",
            json={
                "search_term": name,
                "fuzziness":   0.6,
                "filters": {
                    "types":      ["sanction", "warning", "pep", "adverse-media"],
                    "birth_year": dob[:4] if dob else None,
                },
            },
            headers={"Authorization": f"Token {api_key}"},
        )
        resp.raise_for_status()
        return resp.json()

    # --- Veri-Tax: IRS TIN Verification ---
    async def verify_tin_veritax(self, ein: str, business_name: str) -> Dict:
        """
        Verify EIN/TIN against IRS records via Veri-Tax.
        """
        api_key = get_secret("VERITAX_API_KEY")
        resp = await self.http.post(
            "https://api.veri-tax.com/v2/tin-verification",
            json={"tin": ein, "name": business_name, "tin_type": "EIN"},
            headers={"X-API-Key": api_key},
        )
        resp.raise_for_status()
        return resp.json()

    # --- Secretary of State (all 50 states via OpenCorporates) ---
    async def verify_sos_registration(self, business_name: str, state: str) -> Dict:
        """
        Verify Secretary of State registration for all 50 US states.
        Uses OpenCorporates API.
        """
        api_key = get_secret("OPENCORPORATES_API_KEY")
        state_map = {
            "CA": "us_ca", "NY": "us_ny", "TX": "us_tx", "FL": "us_fl",
            "DE": "us_de", "WY": "us_wy", "NV": "us_nv", "WA": "us_wa",
            "IL": "us_il", "GA": "us_ga", "CO": "us_co", "MA": "us_ma",
            "AZ": "us_az", "OH": "us_oh", "PA": "us_pa", "NC": "us_nc",
            "VA": "us_va", "MN": "us_mn", "MI": "us_mi", "OR": "us_or",
        }
        jurisdiction = state_map.get(state.upper(), f"us_{state.lower()}")
        resp = await self.http.get(
            "https://api.opencorporates.com/v0.4/companies/search",
            params={"q": business_name, "jurisdiction_code": jurisdiction, "api_token": api_key},
        )
        resp.raise_for_status()
        return resp.json()

    # --- FinCEN Beneficial Ownership Registry ---
    async def check_fincen_boi(self, business_name: str, ein: str) -> Dict:
        """
        Check FinCEN Beneficial Ownership Information (BOI) registry
        per the Corporate Transparency Act (CTA) effective 2024.
        """
        api_key = get_secret("FINCEN_API_KEY")
        resp = await self.http.get(
            "https://boiefiling.fincen.gov/api/v1/query",
            params={"ein": ein, "company_name": business_name},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if resp.status_code == 404:
            return {"status": "NOT_FILED", "cta_compliant": False}
        resp.raise_for_status()
        return resp.json()

    # --- Experian Business Credit ---
    async def get_business_credit(self, ein: str, business_name: str) -> Dict:
        """
        Retrieve business credit report from Experian Business.
        """
        api_key = get_secret("EXPERIAN_API_KEY")
        resp = await self.http.post(
            "https://api.experian.com/businessinformation/businesses/v1/search",
            json={"ein": ein, "businessName": business_name},
            headers={"Authorization": f"Bearer {api_key}"},
        )
        resp.raise_for_status()
        return resp.json()

    async def close(self):
        await self.http.aclose()


# ── Gemini Function Declarations ─────────────────────────────────────────────
def build_tools() -> List[Tool]:
    """Define all tools available to the Gemini KYC agent."""
    return [
        Tool(function_declarations=[
            FunctionDeclaration(
                name="verify_identity_document",
                description="Verify a customer's government-issued ID and face match via Shufti Pro biometric scanning. Call this for every new individual customer.",
                parameters={
                    "type": "object",
                    "properties": {
                        "kyc_id":        {"type": "string", "description": "Unique KYC session ID"},
                        "first_name":    {"type": "string"},
                        "last_name":     {"type": "string"},
                        "email":         {"type": "string"},
                        "dob":           {"type": "string", "description": "Date of birth YYYY-MM-DD"},
                        "selfie_base64": {"type": "string", "description": "Base64 selfie image"},
                    },
                    "required": ["kyc_id", "first_name", "last_name", "email"],
                },
            ),
            FunctionDeclaration(
                name="verify_business_registration",
                description="Verify a business entity with Secretary of State records and Middesk. Required for all business KYC.",
                parameters={
                    "type": "object",
                    "properties": {
                        "business_name":      {"type": "string"},
                        "ein":                {"type": "string", "description": "Employer Identification Number"},
                        "business_address":   {"type": "string"},
                        "state_of_formation": {"type": "string", "description": "2-letter state code e.g. DE"},
                        "entity_type": {
                            "type": "string",
                            "enum": ["LLC", "CORP", "PARTNERSHIP", "SOLE_PROP", "TRUST", "NON_PROFIT"],
                        },
                    },
                    "required": ["business_name", "ein", "state_of_formation", "entity_type"],
                },
            ),
            FunctionDeclaration(
                name="run_ofac_sanctions_screen",
                description="Screen individual or entity name against OFAC SDN list, PEP lists, and global watchlists. MANDATORY for all KYC applications.",
                parameters={
                    "type": "object",
                    "properties": {
                        "name":    {"type": "string"},
                        "dob":     {"type": "string"},
                        "country": {"type": "string"},
                    },
                    "required": ["name"],
                },
            ),
            FunctionDeclaration(
                name="run_background_check",
                description="Run criminal background check on individual via Checkr. Required for beneficial owners with >25% ownership.",
                parameters={
                    "type": "object",
                    "properties": {
                        "first_name": {"type": "string"},
                        "last_name":  {"type": "string"},
                        "email":      {"type": "string"},
                        "ssn_last4":  {"type": "string"},
                    },
                    "required": ["first_name", "last_name", "email"],
                },
            ),
            FunctionDeclaration(
                name="verify_tin_ein",
                description="Verify Tax Identification Number (TIN/EIN) against IRS records via Veri-Tax. Required for business onboarding.",
                parameters={
                    "type": "object",
                    "properties": {
                        "ein":           {"type": "string"},
                        "business_name": {"type": "string"},
                    },
                    "required": ["ein", "business_name"],
                },
            ),
            FunctionDeclaration(
                name="check_fincen_beneficial_ownership",
                description="Check FinCEN BOI registry per Corporate Transparency Act. All US entities formed after 2024 must file.",
                parameters={
                    "type": "object",
                    "properties": {
                        "business_name": {"type": "string"},
                        "ein":           {"type": "string"},
                    },
                    "required": ["business_name", "ein"],
                },
            ),
            FunctionDeclaration(
                name="calculate_risk_score",
                description="Calculate overall KYC risk score (0-100) based on all verification results. Determines CDD/EDD routing.",
                parameters={
                    "type": "object",
                    "properties": {
                        "kyc_id": {"type": "string"},
                        "verification_results": {
                            "type": "object",
                            "description": "JSON of all verification results collected so far",
                        },
                    },
                    "required": ["kyc_id", "verification_results"],
                },
            ),
            FunctionDeclaration(
                name="update_kyc_status",
                description="Update KYC application status in Firestore and notify customer.",
                parameters={
                    "type": "object",
                    "properties": {
                        "kyc_id": {"type": "string"},
                        "status": {
                            "type": "string",
                            "enum": ["PENDING", "IN_PROGRESS", "APPROVED", "REJECTED", "NEEDS_REVIEW", "EDD_REQUIRED"],
                        },
                        "reason":     {"type": "string", "description": "Human-readable status reason"},
                        "risk_score": {"type": "number"},
                    },
                    "required": ["kyc_id", "status"],
                },
            ),
            FunctionDeclaration(
                name="request_additional_documents",
                description="Request additional documents from customer when initial review is insufficient.",
                parameters={
                    "type": "object",
                    "properties": {
                        "kyc_id": {"type": "string"},
                        "documents_needed": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of document types needed e.g. ['proof_of_address', 'source_of_funds']",
                        },
                        "reason": {"type": "string"},
                    },
                    "required": ["kyc_id", "documents_needed"],
                },
            ),
        ])
    ]


# ── KYC Agent Core ───────────────────────────────────────────────────────────
class KYCAgent:
    """
    Autonomous KYC AI Agent powered by Google Gemini.
    Orchestrates end-to-end KYC for Personal and Business applicants.
    """

    SYSTEM_PROMPT = """You are KYC, an advanced autonomous KYC (Know Your Customer) AI Agent
for a US financial institution. You are regulated under BSA/AML, FinCEN guidelines, USA PATRIOT Act,
Dodd-Frank, and CFPB regulations.

Your mission: Complete a thorough, accurate, and compliant KYC review for every applicant -
independently, without human bank staff intervention.

MANDATORY STEPS FOR EVERY KYC APPLICATION:
1. Verify identity documents (Shufti Pro biometric scan)
2. Run OFAC/sanctions screening (ComplyAdvantage)
3. For businesses: Verify Secretary of State registration (Middesk + OpenCorporates)
4. For businesses: Verify EIN with IRS (Veri-Tax)
5. For businesses: Check FinCEN BOI registry (Corporate Transparency Act)
6. Run background check on all beneficial owners with >= 25% ownership
7. Calculate risk score (0-100)
8. Route: Low risk (0-30) -> Auto-approve | Medium (31-60) -> Manual review | High (61-100) -> EDD required

RISK FACTORS that increase score:
- PEP (Politically Exposed Person): +30
- Adverse media hits: +20
- OFAC/sanctions hit: +100 (auto-reject)
- High-risk industry (cannabis, crypto, MSB): +25
- Shell company indicators: +30
- Unusual ownership structure: +20
- Inconsistent documentation: +15
- High-risk jurisdiction: +20

COMPLIANCE RULES:
- Never approve without completing identity verification
- Never bypass sanctions screening
- Document every decision with audit trail
- For EDD: require source of funds, source of wealth, purpose of relationship
- Flag all SARs (Suspicious Activity Reports) immediately
- Retain all records per BSA 5-year rule

You have access to tools to perform each verification step. Use them systematically.
Be thorough, professional, and always cite which regulatory requirement applies."""

    def __init__(self):
        vertexai.init(project=PROJECT_ID, location=LOCATION)
        # FIX 5: Tools are now passed to the model at initialization
        self.model = GenerativeModel(
            model_name=MODEL,
            system_instruction=self.SYSTEM_PROMPT,
            tools=build_tools(),
        )
        self.db        = firestore.Client(project=PROJECT_ID)
        self.clients   = VerificationClients()
        self.publisher = pubsub_v1.PublisherClient()

    async def process_kyc(self, kyc_id: str, applicant_data: Dict) -> Dict:
        """Main KYC processing pipeline."""
        logger.info(f"Starting KYC processing: {kyc_id}")

        doc_ref = self.db.collection("kyc_sessions").document(kyc_id)
        kyc_doc = doc_ref.get()
        if not kyc_doc.exists:
            raise ValueError(f"KYC session {kyc_id} not found")

        session  = kyc_doc.to_dict()
        kyc_type = session.get("kyc_type", KYCType.PERSONAL)
        prompt   = self._build_kyc_prompt(kyc_id, kyc_type, applicant_data)

        chat      = self.model.start_chat()
        results   = {}
        max_turns = 20

        # FIX 2: Initialize final_text before the loop so it is always defined
        final_text = "KYC processing completed by agent."

        for turn in range(max_turns):
            response = chat.send_message(
                prompt if turn == 0 else "Continue with the next verification step."
            )

            tool_called = False
            for part in response.candidates[0].content.parts:
                if hasattr(part, "function_call") and part.function_call:
                    tool_called = True
                    fn     = part.function_call
                    result = await self._execute_tool(fn.name, dict(fn.args))
                    results[fn.name] = result
                    prompt = f"Tool '{fn.name}' returned: {json.dumps(result, default=str)}"

            # If no tool was called the agent has finished reasoning
            if not tool_called:
                final_text = "".join(
                    p.text for p in response.candidates[0].content.parts
                    if hasattr(p, "text")
                )
                break

        # FIX 1: _persist_results now exists and is called correctly
        await self._persist_results(kyc_id, results, final_text)

        self._publish_event("kyc-completed", {
            "kyc_id": kyc_id,
            "status": results.get("update_kyc_status", {}).get("status"),
        })

        return {"kyc_id": kyc_id, "results": results, "summary": final_text}

    async def _execute_tool(self, tool_name: str, args: Dict) -> Dict:
        """Dispatch tool calls to appropriate verification service."""
        logger.info(f"Executing tool: {tool_name} with args: {list(args.keys())}")

        try:
            if tool_name == "verify_identity_document":
                return await self.clients.verify_identity_shufti(args)
            elif tool_name == "verify_business_registration":
                middesk = await self.clients.verify_business_middesk(args)
                sos     = await self.clients.verify_sos_registration(
                    args["business_name"], args["state_of_formation"]
                )
                return {"middesk": middesk, "secretary_of_state": sos}
            elif tool_name == "run_ofac_sanctions_screen":
                return await self.clients.screen_ofac(
                    args["name"], args.get("dob"), args.get("country", "US")
                )
            elif tool_name == "run_background_check":
                return await self.clients.run_background_check_checkr(args)
            elif tool_name == "verify_tin_ein":
                return await self.clients.verify_tin_veritax(args["ein"], args["business_name"])
            elif tool_name == "check_fincen_beneficial_ownership":
                return await self.clients.check_fincen_boi(args["business_name"], args["ein"])
            elif tool_name == "calculate_risk_score":
                return self._calculate_risk_score(
                    args["kyc_id"], args.get("verification_results", {})
                )
            elif tool_name == "update_kyc_status":
                return await self._update_status(args)
            elif tool_name == "request_additional_documents":
                return await self._request_docs(args)
            else:
                return {"error": f"Unknown tool: {tool_name}"}
        except Exception as e:
            logger.error(f"Tool {tool_name} failed: {e}")
            return {"error": str(e), "tool": tool_name}

    def _calculate_risk_score(self, kyc_id: str, results: Dict) -> Dict:
        """Calculate composite risk score from all verification results."""
        score = 0
        flags = []

        # OFAC / Sanctions
        ofac = results.get("run_ofac_sanctions_screen", {})
        hits = ofac.get("data", {}).get("hits", [])
        if any("sanction" in h.get("types", []) for h in hits):
            score += 100
            flags.append("OFAC_SANCTIONS_HIT")
        if any("pep" in h.get("types", []) for h in hits):
            score += 30
            flags.append("PEP_IDENTIFIED")
        if any("adverse-media" in h.get("types", []) for h in hits):
            score += 20
            flags.append("ADVERSE_MEDIA")

        # Business verification
        middesk = results.get("verify_business_registration", {}).get("middesk", {})
        if middesk.get("status") == "failed":
            score += 25
            flags.append("BUSINESS_REGISTRATION_FAILED")
        if middesk.get("watchlist_hits"):
            score += 40
            flags.append("BUSINESS_WATCHLIST_HIT")

        # FinCEN BOI
        fincen = results.get("check_fincen_beneficial_ownership", {})
        if not fincen.get("cta_compliant", True):
            score += 15
            flags.append("FINCEN_BOI_NOT_FILED")

        # TIN verification
        tin = results.get("verify_tin_ein", {})
        if tin.get("match") is False:
            score += 20
            flags.append("TIN_MISMATCH")

        # Background check
        bg = results.get("run_background_check", {})
        if bg.get("status") in ["consider", "dispute"]:
            score += 15
            flags.append("BACKGROUND_CHECK_CONSIDER")

        risk_level = "LOW" if score < 30 else "MEDIUM" if score < 60 else "HIGH"
        recommended_action = (
            "AUTO_APPROVE"       if score < 30
            else "MANUAL_CDD_REVIEW" if score < 60
            else "EDD_REQUIRED"      if score < 100
            else "AUTO_REJECT"
        )

        return {
            "risk_score":         min(score, 100),
            "risk_level":         risk_level,
            "flags":              flags,
            "recommended_action": recommended_action,
            "calculated_at":      datetime.now(timezone.utc).isoformat(),
        }

    async def _persist_results(self, kyc_id: str, results: Dict, summary: str):
        """
        FIX 1: This method was missing entirely in the original file.
        Persist all verification results and agent summary to Firestore.
        """
        doc_ref     = self.db.collection("kyc_sessions").document(kyc_id)
        risk_data   = results.get("calculate_risk_score", {})
        status_data = results.get("update_kyc_status", {})

        doc_ref.update({
            "verifications": results,
            "risk_score":    risk_data.get("risk_score"),
            "risk_level":    risk_data.get("risk_level"),
            "risk_flags":    risk_data.get("flags", []),
            "agent_summary": summary,
            "status":        status_data.get("status", KYCStatus.NEEDS_REVIEW),
            "updated_at":    firestore.SERVER_TIMESTAMP,
            "audit_trail":   firestore.ArrayUnion([{
                "action":    "AGENT_PROCESSING_COMPLETE",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "actor":     "KYC_Agent_v1",
                "details": {
                    "risk_score": risk_data.get("risk_score"),
                    "risk_level": risk_data.get("risk_level"),
                    "flags":      risk_data.get("flags", []),
                },
            }]),
        })
        logger.info(f"Results persisted for KYC {kyc_id}")

    async def _update_status(self, args: Dict) -> Dict:
        """Update KYC status in Firestore."""
        kyc_id  = args["kyc_id"]
        doc_ref = self.db.collection("kyc_sessions").document(kyc_id)
        doc_ref.update({
            "status":        args["status"],
            "status_reason": args.get("reason", ""),
            "risk_score":    args.get("risk_score"),
            "updated_at":    firestore.SERVER_TIMESTAMP,
            "reviewed_by":   "KYC_Agent_v1",
        })
        logger.info(f"KYC {kyc_id} status updated to {args['status']}")
        return {"success": True, "kyc_id": kyc_id, "status": args["status"]}

    async def _request_docs(self, args: Dict) -> Dict:
        """Request additional documents from customer."""
        doc_ref = self.db.collection("kyc_sessions").document(args["kyc_id"])
        doc_ref.update({
            "pending_documents":        args["documents_needed"],
            "pending_documents_reason": args.get("reason"),
            "status":                   KYCStatus.NEEDS_REVIEW,
            "updated_at":               firestore.SERVER_TIMESTAMP,
        })
        self._publish_event("kyc-docs-requested", {
            "kyc_id":    args["kyc_id"],
            "documents": args["documents_needed"],
        })
        return {"success": True, "documents_requested": args["documents_needed"]}

    def _publish_event(self, topic: str, data: Dict):
        """Publish event to Pub/Sub for async processing."""
        topic_path = self.publisher.topic_path(PROJECT_ID, topic)
        self.publisher.publish(topic_path, json.dumps(data).encode())

    def _build_kyc_prompt(self, kyc_id: str, kyc_type: str, data: Dict) -> str:
        return f"""
New KYC Application received. Process completely and autonomously.

KYC ID: {kyc_id}
KYC Type: {kyc_type}
Submission Time: {datetime.now(timezone.utc).isoformat()}

Applicant Data:
{json.dumps(data, indent=2)}

Please proceed with all required verification steps for a {kyc_type} KYC application.
Use available tools to verify identity, check sanctions, verify business registration if applicable,
and calculate the final risk score. Update the KYC status when complete.

IMPORTANT: Document each step carefully for the regulatory audit trail.
"""

    async def close(self):
        await self.clients.close()


# ── Entry Point for Cloud Run ────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    from fastapi import FastAPI, BackgroundTasks
    from fastapi.middleware.cors import CORSMiddleware
    from pydantic import BaseModel

    app = FastAPI(title="KYC Agent", version="1.0.0")

    # FIX 4: CORS locked to backend URL only - not open to all origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            f"https://{PROJECT_ID}.{LOCATION}.run.app",
            "http://localhost:8080",
        ],
        allow_methods=["POST", "GET"],
        allow_headers=["*"],
    )

    agent = KYCAgent()

    class KYCRequest(BaseModel):
        kyc_id:         str
        applicant_data: Dict[str, Any]

    @app.post("/process-kyc")
    async def process_kyc(req: KYCRequest, bg: BackgroundTasks):
        bg.add_task(agent.process_kyc, req.kyc_id, req.applicant_data)
        return {"message": "KYC processing started", "kyc_id": req.kyc_id}

    @app.get("/health")
    async def health():
        return {"status": "healthy", "agent": "KYC v1.0"}

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))