# ================= main.py =================
import subprocess
import shlex
import sys
import json
import socket
import ssl
import re
import asyncio
import time
from typing import List, Dict, Any
from datetime import datetime, timedelta
from fastapi import FastAPI, Depends, HTTPException, BackgroundTasks, Request, Body
from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey
from sqlalchemy.orm import relationship, Session
from pydantic import BaseModel, EmailStr, field_validator

# External Libraries
import whois
import dns.resolver
import requests
import urllib3
from fastapi_mail import FastMail, MessageSchema

# PDF Generation Libraries
from reportlab.lib.pagesizes import letter, A4
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image, PageBreak
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.pdfencrypt import StandardEncryption

# Local imports
import auth  # Import auth module
from database import Base, engine, get_db
from fastapi.middleware.cors import CORSMiddleware
from monitor import SmartDetector, MonitorState, monitoring_loop
from urllib.parse import urlparse

# Import Models
from models import User, LoginAttempt, Domain, Monitor

from io import BytesIO
from fastapi.responses import StreamingResponse

# Create tables
Base.metadata.create_all(bind=engine)

# ================= FASTAPI APP =================
app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

state = MonitorState()

# ================= SCHEMAS =================
class RegisterSchema(BaseModel):
    username: str
    email: EmailStr
    password: str

class LoginSchema(BaseModel):
    username: str
    password: str

class ForgotPasswordSchema(BaseModel):
    email: EmailStr

class ResetPasswordSchema(BaseModel):
    token: str
    new_password: str

class StartRequest(BaseModel):
    url: str

    @field_validator('url')
    @classmethod
    def validate_url(cls, v: str):
        v = v.strip()
        if not v.startswith(('http://', 'https://')):
            raise ValueError("URL must start with http:// or https://")
        return v

# Report Schemas
class GlobalReportRequest(BaseModel):
    password: str 

# ================= AUTHENTICATION ROUTES =================
@app.post("/register")
def register(data: RegisterSchema, db: Session = Depends(get_db)):
    return auth.register_user(db, User, data.username, data.email, data.password)

@app.post("/login")
def login(data: LoginSchema, db: Session = Depends(get_db)):
    return auth.login_user(db, User, LoginAttempt, data.username, data.password)

@app.post("/forgot-password")
async def forgot_password(data: ForgotPasswordSchema, db: Session = Depends(get_db)):
    return await auth.forgot_password(db, User, data.email)

@app.post("/reset-password")
def reset_password(data: ResetPasswordSchema, db: Session = Depends(get_db)):
    return auth.reset_password(db, User, data.token, data.new_password)

@app.get("/")
def read_root():
    return {"version": "14.0", "model": "Global-Report-Integrated"}

# ================= GLOBAL REPORT GENERATION =================

def generate_global_monitoring_pdf(password: str):
    """Generates a PDF report for ALL monitors in the current session"""
    buffer = BytesIO()
    encryption = StandardEncryption(password, ownerPassword="CyberGuardAdmin", use128bit=True, canPrint=True)
    
    doc = SimpleDocTemplate(buffer, pagesize=letter, rightMargin=72, leftMargin=72, topMargin=72, bottomMargin=18, encrypt=encryption)
    elements = []
    styles = getSampleStyleSheet()
    
    # Header
    title_style = ParagraphStyle('CustomTitle', parent=styles['Heading1'], fontSize=24, textColor=colors.HexColor('#06b6d4'), spaceAfter=30)
    elements.append(Paragraph("CyberGuard - Global Session Report", title_style))
    elements.append(Paragraph(f"Generated on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", styles['Normal']))
    elements.append(Spacer(1, 20))

    # 1. Summary Section
    total_targets = len(state.targets)
    down_count = 0
    total_latency = 0
    active_latency_count = 0
    
    monitor_list_data = [["Target URL", "Status", "Last Latency (ms)", "Uptime (Est)"]]
    
    for target in state.targets:
        status = state.current_statuses.get(target, "Unknown")
        history = state.histories.get(target, [])
        latency = history[-1] if len(history) > 0 else 0
        
        # Calculate Uptime % based on history
        healthy_count = 0
        if len(history) > 0:
            healthy_count = len([h for h in history if h > 0 and h < 2000])
            uptime_pct = f"{(healthy_count/len(history)*100):.2f}%"
        else:
            uptime_pct = "N/A"

        monitor_list_data.append([target, status, f"{latency:.0f}", uptime_pct])

        if "DOWN" in status or "ERROR" in status or "404" in status:
            down_count += 1
        if latency > 0:
            total_latency += latency
            active_latency_count += 1

    avg_latency = f"{(total_latency / active_latency_count):.0f}" if active_latency_count > 0 else "0"

    summary_data = [
        ["Metric", "Value"],
        ["Total Monitors", str(total_targets)],
        ["Currently Down", str(down_count)],
        ["System Average Latency", f"{avg_latency} ms"],
    ]
    t_summary = Table(summary_data, colWidths=[2.5*inch, 3*inch])
    t_summary.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (1, 0), colors.HexColor('#0a0e17')),
        ('TEXTCOLOR', (0, 0), (1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('GRID', (0, 0), (-1, -1), 1, colors.black),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
    ]))
    elements.append(t_summary)
    elements.append(Spacer(1, 20))

    # 2. Detailed Monitor List
    elements.append(Paragraph("Detailed Monitor Status", styles['Heading2']))
    t_details = Table(monitor_list_data, colWidths=[2.5*inch, 1.5*inch, 1*inch, 1*inch])
    t_details.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#06b6d4')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('VALIGN', (0,0), (-1,-1), 'TOP'),
    ]))
    elements.append(t_details)

    doc.build(elements)
    buffer.seek(0)
    return buffer

@app.post("/monitoring/global-report")
async def download_global_monitoring_report(data: GlobalReportRequest):
    try:
        pdf_buffer = generate_global_monitoring_pdf(data.password)
        return StreamingResponse(pdf_buffer, media_type="application/pdf", headers={
            "Content-Disposition": f"attachment; filename=global_monitoring_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
        })
    except Exception as e:
        print(f"[ERROR] Failed to generate report: {e}")
        raise HTTPException(status_code=500, detail=str(e))

def generate_global_domain_report(user_id: int, db: Session, password: str):
    """Generates a PDF report for ALL tracked domains for a user"""
    buffer = BytesIO()
    encryption = StandardEncryption(password, ownerPassword="CyberGuardAdmin", use128bit=True, canPrint=True)
    doc = SimpleDocTemplate(buffer, pagesize=A4, encrypt=encryption)
    elements = []
    styles = getSampleStyleSheet()

    title_style = ParagraphStyle('CustomTitle', parent=styles['Heading1'], fontSize=22, textColor=colors.HexColor('#06b6d4'))
    elements.append(Paragraph("CyberGuard - Domain Inventory", title_style))
    elements.append(Paragraph(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", styles['Normal']))
    elements.append(Spacer(1, 20))

    domains = db.query(Domain).filter(Domain.user_id == user_id).all()

    table_data = [["Domain Name", "Security Score", "SSL Status", "Registrar", "Expiration"]]
    
    for d in domains:
        ssl_data = json.loads(d.ssl_data) if d.ssl_data else {}
        whois_data = json.loads(d.whois_data) if d.whois_data else {}
        
        table_data.append([
            d.domain_name,
            f"{d.security_score}/100",
            ssl_data.get("status", "Unknown"),
            whois_data.get("registrar", "Unknown"),
            whois_data.get("expires", "Unknown")
        ])

    t = Table(table_data, colWidths=[2.5*inch, 1*inch, 1.5*inch, 2*inch, 1.5*inch])
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0a0e17')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 10),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('VALIGN', (0,0), (-1,-1), 'TOP'),
    ]))
    elements.append(t)

    doc.build(elements)
    buffer.seek(0)
    return buffer

@app.post("/domain/global-report")
async def download_global_domain_report(data: GlobalReportRequest, current_user: User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    try:
        pdf_buffer = generate_global_domain_report(current_user.id, db, data.password)
        return StreamingResponse(pdf_buffer, media_type="application/pdf", headers={
            "Content-Disposition": f"attachment; filename=domain_inventory_{datetime.now().strftime('%Y%m%d')}.pdf"
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ================= HYBRID SUBDOMAIN DISCOVERY =================

# A safe list of high-value subdomains for Active Probing.
# We limit this to ~60 to prevent firewall blocking/rate limiting.
SAFE_SUBDOMAIN_LIST = [
    'www', 'mail', 'ftp', 'webmail', 'smtp', 'pop', 'ns1', 'ns2', 'imap',
    'admin', 'api', 'dev', 'staging', 'test', 'beta', 'portal', 'shop',
    'secure', 'vpn', 'remote', 'blog', 'forum', 'cdn', 'static', 'media',
    'assets', 'img', 'images', 'video', 'app', 'apps', 'mobile', 'm',
    'store', 'support', 'help', 'wiki', 'docs', 'status', 'panel', 'cpanel',
    'webdisk', 'autodiscover', 'autoconfig', 'owa', 'exchange', 'email',
    'relay', 'mx', 'mx1', 'mx2', 'news', 'tv', 'radio', 'chat', 'sip',
    'proxy', 'gateway', 'monitor', 'jenkins', 'git', 'gitlab', 'svn'
]

def get_passive_subdomains_sync(domain: str):
    """
    Synchronous function to query crt.sh (Certificate Transparency logs).
    This is Passive Enumeration - does not touch the target server.
    Uses standard requests library to avoid dependency issues.
    """
    subdomains = set()
    url = f"https://crt.sh/?q=%.{domain}&output=json"
    try:
        # Standard synchronous request
        response = requests.get(url, timeout=15)
        if response.status_code == 200:
            try:
                data = response.json()
                for entry in data:
                    name = entry.get('name_value', '')
                    # Handle wildcards (*.example.com -> example.com)
                    if name.startswith('*.'):
                        name = name[2:]
                    # Filter strictly to the target domain
                    if name.endswith(domain):
                        subdomains.add(name)
            except Exception as json_err:
                print(f"[WARN] JSON parse error from crt.sh: {json_err}")
    except Exception as e:
        print(f"[ERROR] Passive enumeration failed: {e}")
    return list(subdomains)

# ================= WEBSITE MONITORING ROUTES =================

@app.post("/start")
async def start_monitoring(request: StartRequest, background_tasks: BackgroundTasks, current_user: User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    if state.is_monitoring:
        raise HTTPException(status_code=400, detail="Already monitoring")

    parsed = urlparse(request.url)
    domain = parsed.netloc
    scheme = parsed.scheme

    # --- STEP 1: PASSIVE ENUMERATION (Discovery via CT Logs) ---
    print(f"[INFO] Starting Passive Subdomain Enumeration for {domain}...")
    
    # Run the synchronous passive scan in a separate thread to avoid blocking
    loop = asyncio.get_event_loop()
    passive_subs = await loop.run_in_executor(None, get_passive_subdomains_sync, domain)
    
    print(f"[INFO] Passive Scan found {len(passive_subs)} subdomains.")

    # --- STEP 2: ACTIVE PROBING (Limited Safe List) ---
    # We only actively resolve the SAFE_SUBDOMAIN_LIST to catch hidden/internal ones
    # and avoid triggering WAFs/Blocking by resolving thousands of names.
    print("[INFO] Starting Active Probing on safe list...")
    active_subs = []
    
    for sub in SAFE_SUBDOMAIN_LIST:
        full_domain = f"{sub}.{domain}"
        try:
            # Run blocking socket call in thread
            await loop.run_in_executor(None, socket.gethostbyname, full_domain)
            active_subs.append(f"{scheme}://{full_domain}")
        except socket.gaierror:
            pass # Subdomain doesn't exist
    
    print(f"[INFO] Active Scan found {len(active_subs)} additional subdomains.")

    # --- STEP 3: MERGE & DEDUPLICATE ---
    sub_urls = set()
    
    # Add main URL
    sub_urls.add(request.url)
    
    # Add Passive Results (reconstruct URLs)
    for sub in passive_subs:
        sub_urls.add(f"{scheme}://{sub}")
        
    # Add Active Results
    sub_urls.update(active_subs)
    
    state.targets = list(sub_urls)
    state.is_monitoring = True
    state.target_url = request.url
    state.detectors = {t: SmartDetector(alpha=0.15, threshold=2.0) for t in state.targets}
    state.histories = {}
    state.timestamps = {}
    state.baseline_avgs = {}
    state.current_statuses = {t: "Idle" for t in state.targets}
    state.http_status_codes = {t: 0 for t in state.targets}

    # DB Save
    existing_monitor = db.query(Monitor).filter(
        Monitor.user_id == current_user.id,
        Monitor.target_url == request.url
    ).first()

    if existing_monitor:
        existing_monitor.is_active = True
    else:
        new_monitor = Monitor(
            user_id=current_user.id,
            target_url=request.url,
            friendly_name=request.url,
            is_active=True
        )
        db.add(new_monitor)
    
    db.commit()

    background_tasks.add_task(monitoring_loop, state)
    return {
        "message": f"Monitoring Started (Hybrid Mode: {len(passive_subs)} Passive + {len(active_subs)} Active)", 
        "targets": state.targets
    }

@app.post("/stop")
async def stop_monitoring(current_user: User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    state.is_monitoring = False
    for t in state.targets:
        state.current_statuses[t] = "Stopped"
    
    db_monitor = db.query(Monitor).filter(
        Monitor.user_id == current_user.id,
        Monitor.target_url == state.target_url
    ).first()
    
    if db_monitor:
        db_monitor.is_active = False
        db.commit()

    return {"message": "Stopped"}

@app.get("/status")
async def get_status(current_user: User = Depends(auth.get_current_user)):
    return {
        "is_monitoring": state.is_monitoring,
        "target_url": state.target_url,
        "targets": state.targets,
        "current_latencies": {t: state.histories.get(t, [0])[-1] if t in state.histories else 0 for t in state.targets},
        "baseline_avgs": state.baseline_avgs,
        "status_messages": state.current_statuses,
        "histories": state.histories,
        "timestamps": state.timestamps
    }

# ================= DOMAIN TRACKING LOGIC =================
def _get_rdap_info_ultra(domain_name):
    try:
        url = f"https://rdap.org/domain/{domain_name}"
        headers = {'Accept': 'application/rdap+json', 'User-Agent': 'Mozilla/5.0'}
        response = requests.get(url, headers=headers, timeout=15, allow_redirects=True, verify=False)
        if response.status_code == 200:
            data = response.json()
            info = {"registrar": None, "created": None, "expires": None}
            events = data.get("events", [])
            for event in events:
                action = str(event.get("eventAction", "")).lower()
                date_val = event.get("eventDate")
                if "expir" in action: info["expires"] = date_val
                if "regist" in action or "creat" in action: info["created"] = date_val
            entities = data.get("entities", [])
            for entity in entities:
                roles = [str(r).lower() for r in entity.get("roles", [])]
                if "registrar" in roles:
                    vcard = entity.get("vcardArray")
                    if vcard and isinstance(vcard, list) and len(vcard) > 1:
                        for item in vcard[1]:
                            if isinstance(item, list) and len(item) > 3 and item[0] == "fn":
                                info["registrar"] = item[3]; break
                    if not info["registrar"]:
                        handle = entity.get("handle")
                        if handle: info["registrar"] = handle
                    if not info["registrar"]: info["registrar"] = "Redacted / Privacy Service"
            return info, "RDAP"
        else: return None, "Error"
    except Exception as e: print(f"[ERROR] RDAP Exception: {e}"); return None, "Error"

def _parse_date_string(date_str):
    if not date_str: return None
    date_formats = ["%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%Y/%m/%d", "%d/%m/%Y", "%Y.%m.%d", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"]
    clean_str = str(date_str).split('T')[0].split('+')[0].split('Z')[0]
    for fmt in date_formats:
        try: return datetime.strptime(clean_str, fmt)
        except ValueError: continue
    return None

async def _send_expiry_alert(email: str, domain_name: str, expiry_date: str, days_left: int):
    try:
        subject = f"⚠️ URGENT: {domain_name} Expiring in {days_left} Days"
        body = f"<html><body><h2 style='color: #d32f2f;'>Domain Expiration Alert</h2><p>The domain <strong>{domain_name}</strong> is expiring soon.</p><ul><li>Expiration Date: {expiry_date}</li><li>Days Remaining: <strong>{days_left}</strong></li></ul><p>Please renew your domain immediately to avoid service disruption.</p></body></html>"
        conf = auth.conf
        message = MessageSchema(subject=subject, recipients=[email], body=body, subtype="html")
        fm = FastMail(conf)
        await fm.send_message(message)
        print(f"[SUCCESS] Sent expiry alert to {email}")
    except Exception as e: print(f"[ERROR] Failed to send alert: {e}")

def _get_cert_via_openssl(domain_name):
    try:
        cmd = f"openssl s_client -connect {domain_name}:443 -servername {domain_name} -showcerts"
        result = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        if result.returncode != 0: return None
        output = result.stdout + result.stderr
        expiry_match = re.search(r'Not After\s*:\s*(.*)$', output, re.IGNORECASE | re.MULTILINE)
        expiry_date = None
        if expiry_match:
            raw_expiry = expiry_match.group(1).strip()
            expiry_date = raw_expiry.replace("GMT", "").strip()
            expiry_date = ' '.join(expiry_date.split())
        if expiry_date: return {"status": "Valid", "expires": expiry_date}
        else: return None
    except FileNotFoundError: return "NOT_INSTALLED"
    except Exception as e: return None

def _perform_scan(domain: Domain, db: Session):
    domain_name = domain.domain_name
    score = 0
    ssl_info = {"status": "Unknown", "expires": None}
    whois_info = {"registrar": "Unknown", "created": None, "expires": None}
    dns_info = {"A": [], "MX": [], "NS": []}
    print(f"--- SCANNING {domain_name} ---")
    # RDAP
    rdap_data, source = _get_rdap_info_ultra(domain_name)
    if rdap_data:
        if rdap_data.get("registrar"): whois_info["registrar"] = rdap_data["registrar"]; score += 30
        if rdap_data.get("created"): whois_info["created"] = rdap_data["created"]; score += 10
        if rdap_data.get("expires"): whois_info["expires"] = rdap_data["expires"]; score += 10
    # Fallback Whois
    if not rdap_data or not whois_info["expires"] or whois_info["registrar"] == "Unknown":
        try:
            w = whois.whois(domain_name)
            if whois_info["registrar"] == "Unknown" and w.registrar:
                val = w.registrar[0] if isinstance(w.registrar, list) else w.registrar
                whois_info["registrar"] = val
            if not whois_info["created"] and w.creation_date:
                d = w.creation_date[0] if isinstance(w.creation_date, list) else w.creation_date
                whois_info["created"] = d.isoformat() if hasattr(d, 'isoformat') else str(d)
            if not whois_info["expires"] and w.expiration_date:
                d = w.expiration_date[0] if isinstance(w.expiration_date, list) else w.expiration_date
                whois_info["expires"] = d.isoformat() if hasattr(d, 'isoformat') else str(d)
        except Exception: pass
    # DNS
    try: answers = dns.resolver.resolve(domain_name, 'A'); dns_info["A"] = [rdata.address for rdata in answers]; score += 10
    except Exception: pass
    try: answers = dns.resolver.resolve(domain_name, 'MX'); dns_info["MX"] = [rdata.exchange.to_text() for rdata in answers]; score += 10
    except Exception: pass
    try: answers = dns.resolver.resolve(domain_name, 'NS'); dns_info["NS"] = [rdata.to_text() for rdata in answers]; score += 10
    except Exception: pass
    # SSL
    ssl_result = _get_cert_via_openssl(domain_name)
    if ssl_result and ssl_result != "NOT_INSTALLED":
        ssl_info["status"] = ssl_result["status"]
        if ssl_result.get("expires"):
            try:
                raw_expiry = ssl_result["expires"]
                time_str = raw_expiry.split(" GMT")[0].strip() if "GMT" in raw_expiry else raw_expiry
                parsed_time = time.strptime(time_str, "%b %d %H:%M:%S %Y")
                ssl_info["expires"] = parsed_time.strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception: ssl_info["expires"] = ssl_result["expires"]
    else:
        is_https_valid = False
        try: r = requests.head(f"https://{domain_name}", timeout=5, allow_redirects=True, verify=False); is_https_valid = (r.status_code < 500)
        except Exception: pass
        if is_https_valid:
            ssl_info["status"] = "Valid"
            try:
                ip_address = socket.gethostbyname(domain_name)
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
                with socket.create_connection((ip_address, 443), timeout=5) as sock:
                    with context.wrap_socket(sock, server_hostname=domain_name) as ssock:
                        cert = ssock.getpeercert()
                        ssl_info["expires"] = cert.get('notAfter')
            except Exception: pass 
        else: ssl_info["status"] = "Invalid / No SSL"
    # Alert
    if whois_info["expires"]:
        exp_date_obj = _parse_date_string(whois_info["expires"])
        if exp_date_obj:
            days_remaining = (exp_date_obj - datetime.utcnow()).days
            if days_remaining <= 30:
                recipient_email = domain.owner.email if domain.owner else auth.conf.MAIL_FROM
                try:
                    loop = asyncio.get_event_loop()
                    if loop.is_running(): asyncio.create_task(_send_expiry_alert(recipient_email, domain_name, whois_info["expires"], days_remaining))
                    else: asyncio.run(_send_expiry_alert(recipient_email, domain_name, whois_info["expires"], days_remaining))
                except Exception: pass
    # Update DB
    domain.security_score = score
    domain.last_scanned = datetime.utcnow()
    domain.ssl_data = json.dumps(ssl_info)
    domain.whois_data = json.dumps(whois_info)
    domain.dns_data = json.dumps(dns_info)
    db.commit()
    print(f"--- DONE {domain_name} (Score: {score}) ---")

# ================= DOMAIN ROUTES =================

@app.get("/domain/list")
def get_domain_list(current_user: User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    domains = db.query(Domain).filter(Domain.user_id == current_user.id).all()
    return [{"id": d.id, "domain_name": d.domain_name, "security_score": d.security_score} for d in domains]

@app.post("/domain/add")
async def add_domain(request: Request, current_user: User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    body_bytes = await request.body()
    domain_input = body_bytes.decode("utf-8").strip().strip('"').strip("'")
    parsed = urlparse(domain_input)
    clean_domain = parsed.netloc if parsed.netloc else parsed.path
    clean_domain = clean_domain.lower()
    if not clean_domain or "." not in clean_domain: raise HTTPException(status_code=400, detail="Invalid domain name")

    existing = db.query(Domain).filter(Domain.domain_name == clean_domain, Domain.user_id == current_user.id).first()
    
    if existing:
        _perform_scan(existing, db)
        return {"message": "Domain refreshed", "id": existing.id}
    
    new_domain = Domain(
        domain_name=clean_domain, 
        security_score=0, 
        user_id=current_user.id, 
        ssl_data='{}', whois_data='{}', dns_data='{}'
    )
    db.add(new_domain)
    db.commit()
    db.refresh(new_domain)
    _perform_scan(new_domain, db)
    return {"message": "Domain added and scanned", "id": new_domain.id}

@app.get("/domain/detail/{id}")
def get_domain_detail(id: int, current_user: User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    domain = db.query(Domain).filter(Domain.id == id, Domain.user_id == current_user.id).first()
    if not domain: 
        raise HTTPException(status_code=404, detail="Domain not found")
    
    try:
        ssl_data = json.loads(domain.ssl_data)
        whois_data = json.loads(domain.whois_data) 
        dns_data = json.loads(domain.dns_data)
    except:
        ssl_data, whois_data, dns_data = {}, {}, {}

    return {
        "id": domain.id,
        "domain_name": domain.domain_name,
        "security_score": domain.security_score,
        "last_scanned": domain.last_scanned,
        "ssl_status": ssl_data.get("status", "Unknown"),
        "ssl_expires": ssl_data.get("expires"),
        "ssl_issuer": ssl_data.get("issuer", "Unknown"), 
        "registrar": whois_data.get("registrar", "Unknown"),
        "creation_date": whois_data.get("created"), 
        "expiration_date": whois_data.get("expires"),
        "dns_records": dns_data
    }

@app.post("/domain/scan/{id}")
def trigger_scan(id: int, current_user: User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    domain = db.query(Domain).filter(Domain.id == id, Domain.user_id == current_user.id).first()
    if not domain: raise HTTPException(status_code=404, detail="Domain not found")
    _perform_scan(domain, db)
    return {"message": "Live scan complete", "security_score": domain.security_score}

@app.delete("/domain/{id}")
def delete_domain(id: int, current_user: User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    domain = db.query(Domain).filter(Domain.id == id, Domain.user_id == current_user.id).first()
    if not domain: raise HTTPException(status_code=404, detail="Domain not found")
    db.delete(domain)
    db.commit()
    return {"message": "Domain deleted successfully"}