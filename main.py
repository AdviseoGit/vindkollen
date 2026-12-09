"""
Vindkollen backend.

Serves the static site, persists leads from the hero/footer email forms
and the kalkylator-driven "marknadsrapport" funnel, and exposes a small
public stats endpoint that powers social-proof counters on the front-end.

Audience: (1) Swedish landowners looking to host wind turbines,
          (2) Swedish municipalities and organisations evaluating wind power.
"""

import asyncio
import hashlib
import hmac
import os
import json
import re
import urllib.parse
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, BackgroundTasks
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from mailer import send_email, notify_owner
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, Text, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

load_dotenv()

# ---------------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------------

DATABASE_URL = os.environ.get("DATABASE_URL")

# Normalise the Railway-style URL into an asyncpg DSN.
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+asyncpg://", 1)
elif DATABASE_URL and DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)

if DATABASE_URL:
    engine = create_async_engine(DATABASE_URL, echo=False)
    async_session = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
else:
    engine = None
    async_session = None


class Base(DeclarativeBase):
    pass


class Lead(Base):
    """A subscriber/lead captured via any form on the site."""

    __tablename__ = "vindkollen_leads"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), nullable=False, unique=True, index=True)
    name = Column(String(255), nullable=True)
    municipality = Column(String(255), nullable=True)
    # Free-form metadata about how the lead arrived (hero form, kalkylator, etc.)
    source = Column(String(64), nullable=True, default="unknown")
    # Property address (optional — only collected by the kalkylator funnel).
    property_address = Column(String(512), nullable=True)
    # Snapshot of the calculator inputs/output at the moment the lead was captured.
    elarea = Column(String(8), nullable=True)
    distance_m = Column(Integer, nullable=True)
    turbine_height_m = Column(Integer, nullable=True)
    turbine_count = Column(Integer, nullable=True)
    estimated_compensation_sek = Column(Float, nullable=True)
    promille = Column(Float, nullable=True)

    # --- Lead-silo (se leads.py) -------------------------------------------
    # Vilken publik leadet tillhör avgör både uppföljning och vad det är värt.
    segment = Column(String(32), nullable=True, index=True)
    # Län + elområde gör att flödet kan säljas regionsexklusivt utan att köparna
    # krockar med varandra.
    county = Column(String(64), nullable=True, index=True)
    phone = Column(String(32), nullable=True)
    organisation = Column(String(255), nullable=True)
    role = Column(String(128), nullable=True)
    land_hectares = Column(Integer, nullable=True)
    project_stage = Column(String(32), nullable=True)
    timeframe = Column(String(16), nullable=True)
    wants_legal_help = Column(Boolean, nullable=True)
    wants_projector_contact = Column(Boolean, nullable=True)
    consent_partner_share = Column(Boolean, nullable=True)
    lead_score = Column(Integer, nullable=True, index=True)
    lead_tier = Column(String(1), nullable=True, index=True)
    message = Column(Text, nullable=True)
    # Bevakning (/bevakning): närboende som vill ha mejl om projekt i sin kommun.
    watch_active = Column(Boolean, nullable=True)
    watch_municipality = Column(String(255), nullable=True)
    watch_project = Column(String(255), nullable=True)
    # Outbox mot core.leads: NULL = ej synkad ännu.
    core_synced_at = Column(DateTime, nullable=True)
    core_sync_error = Column(String(255), nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class Partner(Base):
    """En köpare av leads: projektör, jurist, rådgivare eller kommunrådgivning.

    Täckningen (silo + län/elområde) är det som gör regionsexklusiviteten
    hanterbar — två projektörer i olika elområden kan ligga i samma register
    utan att någonsin få samma lead.
    """

    __tablename__ = "vindkollen_partners"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    kind = Column(String(32), nullable=False)  # se matching.PARTNER_KINDS
    email = Column(String(255), nullable=False)
    contact_name = Column(String(255), nullable=True)
    # Kommaseparerade listor. Tom = ingen begränsning.
    segments = Column(String(255), nullable=True)
    counties = Column(String(512), nullable=True)
    elareas = Column(String(64), nullable=True)
    min_score = Column(Integer, nullable=True, default=0)
    monthly_cap = Column(Integer, nullable=True)
    priority = Column(Integer, nullable=True, default=0)
    exclusive = Column(Boolean, nullable=False, default=False)
    requires_consent = Column(Boolean, nullable=False, default=True)
    # "kall" = inget avtal ännu, utskicket skrivs som en presentation där leadet
    # är pitchen. "avtalad" = etablerad partner, kortare mejl utan säljdel.
    relationship = Column(String(16), nullable=False, default="kall")
    # Av som standard. Slås på först när det finns ett avtal som säger att
    # partnern får ta emot leads utan manuell granskning.
    auto_send = Column(Boolean, nullable=False, default=False)
    active = Column(Boolean, nullable=False, default=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class LeadAssignment(Base):
    """Logg över vilket lead som lämnats till vem, och när.

    Behövs för tre saker: att aldrig skicka samma lead till två konkurrenter,
    att kunna fakturera, och att kunna svara på vart en persons uppgifter tagit
    vägen om hen frågar.
    """

    __tablename__ = "vindkollen_lead_assignments"

    id = Column(Integer, primary_key=True, index=True)
    lead_id = Column(Integer, nullable=False, index=True)
    partner_id = Column(Integer, nullable=False, index=True)
    # pending = köad bakom en rådgivare, släpps när release_at passerat
    status = Column(String(16), nullable=False, default="sent")  # sent | pending | failed
    release_at = Column(DateTime, nullable=True, index=True)
    approved_by = Column(String(32), nullable=True)  # "manual" | "auto" | "auto-slapp"
    detail = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class DirectoryContact(Base):
    """Kontaktadress som hämtats från en katalogaktörs egen sida.

    Ligger i databasen och inte i directory.json, eftersom filsystemet på
    Railway är flyktigt — en adress som skrevs till filen hade försvunnit vid
    nästa deploy. Statusen styr allt: en adress används skarpt först när den
    bekräftats.
    """

    __tablename__ = "vindkollen_directory_contacts"

    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(64), nullable=False, unique=True, index=True)
    name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=True)
    source_url = Column(String(512), nullable=True)
    candidates = Column(Text, nullable=True)  # övriga träffar, kommaseparerat
    status = Column(String(16), nullable=False, default="foreslagen")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class Post(Base):
    __tablename__ = "vindkollen_posts"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False)
    content = Column(Text, nullable=False)
    category = Column(String(100))
    published_at = Column(DateTime, default=datetime.utcnow)


# Lightweight idempotent migrations.
#
# Base.metadata.create_all() only creates *missing* tables — it never alters
# existing ones. The production `vindkollen_leads` table predates this cycle
# and was missing the eight columns we added when we built the kalkylator
# lead-capture funnel. Without these, the INSERT statements in /api/lead
# and /api/lead/report 500 out.
#
# Each statement is idempotent (IF NOT EXISTS / DO NOTHING) and safe to run
# on every boot.
_MIGRATIONS = [
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS source VARCHAR(64)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS property_address VARCHAR(512)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS elarea VARCHAR(8)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS distance_m INTEGER",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS turbine_height_m INTEGER",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS turbine_count INTEGER",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS estimated_compensation_sek DOUBLE PRECISION",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS promille DOUBLE PRECISION",
    # Lead-silo-kolumnerna (segment, geografi, kvalificering, poäng).
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS segment VARCHAR(32)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS county VARCHAR(64)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS phone VARCHAR(32)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS organisation VARCHAR(255)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS role VARCHAR(128)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS land_hectares INTEGER",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS project_stage VARCHAR(32)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS timeframe VARCHAR(16)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS wants_legal_help BOOLEAN",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS wants_projector_contact BOOLEAN",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS consent_partner_share BOOLEAN",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS lead_score INTEGER",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS lead_tier VARCHAR(1)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS message TEXT",
    # Bevakningen på /bevakning.
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS watch_active BOOLEAN",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS watch_municipality VARCHAR(255)",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS watch_project VARCHAR(255)",
    # Outbox mot core.leads (se _sync_pending_core_leads).
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS core_synced_at TIMESTAMP",
    "ALTER TABLE vindkollen_leads ADD COLUMN IF NOT EXISTS core_sync_error VARCHAR(255)",
    # The new model marks created_at with index=True; back-fill the index.
    "CREATE INDEX IF NOT EXISTS ix_vindkollen_leads_created_at ON vindkollen_leads (created_at)",
    # Silo-uppslagningarna vi faktiskt kör: per segment, per län, per poäng.
    "CREATE INDEX IF NOT EXISTS ix_vindkollen_leads_segment ON vindkollen_leads (segment)",
    "CREATE INDEX IF NOT EXISTS ix_vindkollen_leads_county ON vindkollen_leads (county)",
    "CREATE INDEX IF NOT EXISTS ix_vindkollen_leads_lead_score ON vindkollen_leads (lead_score)",
    "CREATE INDEX IF NOT EXISTS ix_vindkollen_leads_lead_tier ON vindkollen_leads (lead_tier)",
    # Kön för överlämningar som väntar bakom en rådgivare.
    "ALTER TABLE vindkollen_lead_assignments ADD COLUMN IF NOT EXISTS release_at TIMESTAMP",
    "ALTER TABLE vindkollen_partners ADD COLUMN IF NOT EXISTS relationship VARCHAR(16) "
    "DEFAULT 'kall' NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_vindkollen_assignments_release_at "
    "ON vindkollen_lead_assignments (release_at)",
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    if engine:
        async with engine.begin() as conn:
            # 1. Create any tables that don't exist yet (handles fresh DBs).
            await conn.run_sync(Base.metadata.create_all)
            # 2. Apply additive schema migrations against existing tables.
            for stmt in _MIGRATIONS:
                try:
                    await conn.execute(text(stmt))
                except Exception as exc:  # noqa: BLE001 — log and continue
                    # Don't let a single failed migration prevent the app
                    # from booting. The most likely cause is a fresh DB
                    # where the table was just created with all columns.
                    print(f"[migration] skipped {stmt!r}: {exc}")
    sync_task = asyncio.create_task(_core_sync_loop()) if async_session else None
    price_task = asyncio.create_task(_elpris_loop())
    yield
    price_task.cancel()
    if sync_task:
        sync_task.cancel()
    if engine:
        await engine.dispose()


app = FastAPI(title="Vindkollen", lifespan=lifespan)

import mailer
import report as vk_report
import leads as vk_leads
import matching as vk_matching
import directory as vk_directory
import contacts as vk_contacts
import elpris as vk_elpris


async def _elpris_loop() -> None:
    """Hämta elpriserna vid start och sedan en gång per dygn.

    Misslyckas hämtningen görs ett nytt försök efter en timme; under tiden
    räknar kalkylatorerna på senast hämtade pris eller på reservtalen.
    """
    while True:
        try:
            await run_in_threadpool(vk_elpris.refresh)
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(3600 if vk_elpris.status()["error"] else 86400)


@app.get("/api/elpris")
async def api_elpris():
    """Elpriset kalkylatorerna räknar på, per elområde (öre/kWh)."""
    data = vk_elpris.current()
    # Reservtalen ska inte fastna i en cache medan hämtningen pågår.
    cache = "public, max-age=3600" if data["source"] == "entsoe" else "no-store"
    return JSONResponse(
        {**data, "status": vk_elpris.status()},
        headers={"Cache-Control": cache},
    )

# Publik bas-URL, används i godkännandelänkarna i ägarnotisen.
BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://vindkoll.se").rstrip("/")


def _deliver_report(data: dict, proposal_html: str = ""):
    pdf = None
    try:
        pdf = vk_report.build_report_pdf(data)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # noqa: BLE001
        # fpdf2 drar in cryptography, som kan kasta en pyo3-panic. Den ärver
        # från BaseException och slapp därför igenom ett vanligt `except
        # Exception` — och sänkte hela leveransen fast leadet redan var sparat.
        # Rapporten är trevlig att ha; mejlet och ägarnotisen är affären.
        print(f"[report] PDF build failed: {e}")
    atts = [("Vindkollen-marknadsrapport.pdf", pdf, "application/pdf")] if pdf else None
    mailer.send_email(
        data["email"],
        "Din vindkraftsrapport från Vindkollen",
        vk_report.build_user_email_html(data),
        attachments=atts,
    )
    # Samma notisformat som silo-formulären: silo och poäng i ämnesraden, så
    # att alla leads kan triageras i inkorgen oavsett vilket formulär de kom via.
    score = data.get("lead_score") or 0
    tier = data.get("lead_tier") or vk_leads.tier_for_score(score)
    label = vk_leads.segment_label(data.get("segment"))
    region = data.get("county") or data.get("elarea") or "okänd region"
    mailer.notify_owner(
        f"[{tier}·{score}] {label} – {region} | Vindkollen (kalkylator)",
        vk_leads.build_owner_email_html(data, score, tier)
        + (proposal_html or "")
        + vk_report.build_owner_email_html(data),
        reply_to=data.get("email"),
    )


def _deliver_qualified(data: dict, score: int, tier: str, proposal_html: str = ""):
    """Bekräftelse till leadet + prioriterad notis till oss.

    Ämnesraden på ägarnotisen bär silo och tier så att A-leads syns direkt i
    inkorgen utan att mejlet behöver öppnas. `proposal_html` är matchningens
    förslag på mottagare med godkännandelänk — själva utskicket till partnern
    sker först när länken bekräftats.
    """
    try:
        mailer.send_email(
            data["email"],
            "Tack – dina uppgifter är mottagna | Vindkollen",
            vk_leads.build_welcome_email_html(data),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[qualify] welcome mail failed: {e}")

    label = vk_leads.segment_label(data.get("segment"))
    region = data.get("county") or data.get("elarea") or "okänd region"
    mailer.notify_owner(
        f"[{tier}·{score}] {label} – {region} | Vindkollen",
        vk_leads.build_owner_email_html(data, score, tier) + (proposal_html or ""),
        reply_to=data.get("email"),
    )


# ---------------------------------------------------------------------------
# Matchning mot partnerregistret
# ---------------------------------------------------------------------------


def _handover_token(lead_id: int, partner_id: int) -> Optional[str]:
    """Signerad engångsidentitet för en överlämning.

    Signeras med INTERNAL_API_KEY. Saknas nyckeln kan vi inte signera, och då
    ska ingen länk skickas ut alls — hellre ett förslag utan knapp än en länk
    vem som helst kan gissa.
    """
    key = os.environ.get("INTERNAL_API_KEY")
    if not key:
        return None
    sig = hmac.new(key.encode(), f"{lead_id}:{partner_id}".encode(), hashlib.sha256).hexdigest()
    return f"{lead_id}-{partner_id}-{sig[:32]}"


def _slug(name: str) -> str:
    """URL-säker nyckel för ett aktörsnamn.

    Namnet självt kan inte ligga i sökvägen: FastAPI URL-avkodar path-parametern
    innan den når hit, så '%20' blir mellanslag och HMAC:en jämförs mot en annan
    sträng än den signerades över. Slugen slås i stället upp mot katalogen.
    """
    return "".join(c for c in name.lower().replace("å", "a").replace("ä", "a")
                   .replace("ö", "o") if c.isalnum())


def _directory_entry_by_slug(slug: str) -> Optional[dict]:
    return next((e for e in vk_directory.load() if _slug(e["name"]) == slug), None)


def _directory_token(lead_id: int, name: str) -> Optional[str]:
    """Signerad länk för 'lägg till aktören i registret och skicka leadet'."""
    key = os.environ.get("INTERNAL_API_KEY")
    if not key:
        return None
    slug = _slug(name)
    sig = hmac.new(key.encode(), f"kat:{lead_id}:{slug}".encode(), hashlib.sha256).hexdigest()
    return f"{lead_id}-{slug}-{sig[:32]}"


def _parse_directory_token(token: str):
    """Returnera (lead_id, katalogpost) om signaturen håller.

    Slugen är ren alfanumerisk, så tre delar separerade av bindestreck räcker.
    """
    parts = (token or "").split("-")
    if len(parts) != 3 or not parts[0].isdigit():
        return None
    lead_id, slug = int(parts[0]), parts[1]
    entry = _directory_entry_by_slug(slug)
    if not entry:
        return None
    expected = _directory_token(lead_id, entry["name"])
    if not expected or not hmac.compare_digest(expected, token):
        return None
    return lead_id, entry


def _parse_handover_token(token: str):
    """Returnera (lead_id, partner_id) om signaturen håller, annars None."""
    try:
        lead_id_s, partner_id_s, sig = token.split("-", 2)
        lead_id, partner_id = int(lead_id_s), int(partner_id_s)
    except (ValueError, AttributeError):
        return None
    expected = _handover_token(lead_id, partner_id)
    if not expected or not hmac.compare_digest(expected, token):
        return None
    return lead_id, partner_id


async def _match_and_stage(session, email: str):
    """Matcha ett nyss sparat lead och förbered utskicken.

    Returnerar (lead, förslags-HTML till ägarnotisen, partners med auto_send).
    Tilldelningarna loggas här; själva mejlen skickas som bakgrundsuppgifter av
    anroparen, så att svaret till besökaren inte väntar på SMTP.
    """
    stored = (await session.execute(
        select(Lead).where(Lead.email == email)
    )).scalar_one_or_none()
    if not stored:
        return None, "", []

    matches, rejected = await _match_for_lead(session, stored)
    proposal_html = vk_matching.build_proposal_html(
        stored, matches, rejected, BASE_URL,
        lambda p: _handover_token(stored.id, p.id) or "",
    )

    # Fyll på med aktörer ur branschkatalogen som täcker leadets område men
    # ännu inte finns i registret. Det är så listan växer: en region får sina
    # köpare när det kommer ett lead därifrån, inte i förväg.
    kanda = {p.name for p in (await session.execute(select(Partner))).scalars().all()}
    # Adresser vi hämtat och du bekräftat räknas som katalogens egna.
    bekraftade = await _bekraftade_adresser(session)
    kandidater = vk_directory.candidates_for(stored, kanda, kontakter=bekraftade,
                                             slug_for=_slug)
    proposal_html += vk_directory.build_suggestions_html(
        stored, kandidater, BASE_URL,
        lambda e: _directory_token(stored.id, e["name"]) or "",
    )
    # Bara partners med uttryckligt auto_send går ut utan granskning, och högst
    # en per typ — samma urval som förslaget i mejlet.
    auto_partners = [p for p in vk_matching.best_per_group(matches) if p.auto_send]

    # Rådgivaren först, projektören efter karenstiden. Poängen är att markägaren
    # ska hinna få råd innan motparten ringer.
    send_now, held = vk_matching.split_by_order(auto_partners)
    release_at = datetime.utcnow() + timedelta(days=vk_matching.HOLD_DAYS)

    for p in send_now:
        session.add(LeadAssignment(
            lead_id=stored.id, partner_id=p.id, status="sent", approved_by="auto",
        ))
    for p in held:
        session.add(LeadAssignment(
            lead_id=stored.id, partner_id=p.id, status="pending",
            release_at=release_at, approved_by="auto",
        ))
    if send_now or held:
        await session.commit()
    return stored, proposal_html, send_now


async def _match_for_lead(session, lead):
    """Rangordna partners för ett lead. Returnerar (matchningar, avvisade)."""
    partners = (await session.execute(select(Partner))).scalars().all()
    if not partners:
        return [], []

    month_start = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    counts_q = await session.execute(
        select(LeadAssignment.partner_id, func.count(LeadAssignment.id))
        .where(LeadAssignment.created_at >= month_start,
               LeadAssignment.status == "sent")
        .group_by(LeadAssignment.partner_id)
    )
    counts = dict(counts_q.all())

    assigned_q = await session.execute(
        select(LeadAssignment.partner_id).where(LeadAssignment.lead_id == lead.id)
    )
    already = set(assigned_q.scalars().all())

    return vk_matching.rank_partners(lead, partners, counts, already)


def _send_handover(lead, partner, approved_by: str):
    """Skicka leadet till partnern. Returnerar (ok, detalj)."""
    ok, info = mailer.send_email(
        partner.email,
        vk_matching.handover_subject(lead, partner),
        vk_matching.build_handover_email_html(lead, partner),
        reply_to=lead.email,
    )
    print(f"[handover] lead={lead.id} partner={partner.id} by={approved_by} ok={ok} {info}")

    # Berätta för leadet vem som fått uppgifterna. Samtycket namnger ingen
    # mottagare, så det här mejlet är både det ärliga och det praktiska:
    # den som ångrar sig säger till nu i stället för när telefonen ringer.
    if ok:
        try:
            mailer.send_email(
                lead.email,
                f"Vi har förmedlat din förfrågan till {partner.name} | Vindkollen",
                vk_matching.build_lead_notice_html(lead, partner),
            )
        except Exception as e:  # noqa: BLE001
            print(f"[handover] notice to lead failed: {e}")

    return ok, info


def _deliver_newsletter(email: str, source: str):
    """Bekräftelse på en nyhetsbrevsanmälan — och en andra chans att kvalificera.

    Nyhetsbrevsrutorna fångar bara en mejladress. Ett sådant lead har varken
    silo, län eller poäng, och kan därför aldrig förmedlas vidare: det saknar
    allt matchningen behöver. Tidigare skickade det här mejlet alla vidare till
    kalkylatorn oavsett vem de var, och frågan om vem de faktiskt är ställdes
    aldrig.

    Nu ställs den. Tre vägar, en per silo, till sidor som har ett formulär som
    poängsätter och matchar. Det kostar ingenting att fråga och det är den enda
    chansen vi har att göra en adress till något förmedlingsbart.
    """
    knapp = ("display:inline-block;padding:11px 18px;border-radius:9px;"
             "text-decoration:none;font-weight:600;font-size:14px;margin:0 6px 8px 0")
    html = f"""\
<div style="font-family:Segoe UI,Arial,sans-serif;max-width:560px;margin:auto;color:#1e293b">
  <div style="background:#105e4e;color:#fff;padding:22px 24px;border-radius:12px 12px 0 0">
    <h2 style="margin:0;font-size:20px">Välkommen till Vindkollen</h2>
  </div>
  <div style="border:1px solid #e2e8f0;border-top:0;border-radius:0 0 12px 12px;padding:24px">
    <p>Tack — du är med på listan. Vi följer lagen om intäktsdelning och
       ersättningsnivåerna i varje elområde, och hör av oss när något faktiskt
       förändras. Inga veckoutskick för sakens skull.</p>
    <p style="margin-top:20px"><b>En sak till, så att det vi skickar blir
       relevant:</b> vad gäller för dig?</p>
    <p style="margin:14px 0 4px">
      <a href="https://vindkoll.se/markagare" style="{knapp};background:#105e4e;color:#fff">Jag äger mark</a>
      <a href="https://vindkoll.se/narboende" style="{knapp};background:#e2e8f0;color:#1e293b">Jag bor nära verk</a>
      <a href="https://vindkoll.se/kommun" style="{knapp};background:#e2e8f0;color:#1e293b">Jag jobbar i en kommun</a>
    </p>
    <p style="font-size:13px;color:#64748b">Tar en minut. Vi kan inte säga något
       vettigt om ersättning utan att veta var du bor och om marken är din —
       nivåerna skiljer sig med en faktor tio mellan de tre fallen.</p>
    <p style="margin-top:22px;font-size:14px">Vill du ha en siffra direkt:
       <a href="https://vindkoll.se/kalkylator" style="color:#105e4e">ersättningskalkylatorn</a>
       för närboende, eller
       <a href="https://vindkoll.se/arrendekalkylator" style="color:#105e4e">arrendekalkylatorn</a>
       om du äger marken.</p>
    <p style="margin-top:20px">Vänliga hälsningar,<br><b>Vindkollen</b></p>
  </div>
</div>"""
    try:
        mailer.send_email(email, "Välkommen till Vindkollen", html)
    except Exception as e:
        print(f"Failed to send newsletter email: {e}")
    mailer.notify_owner("Ny prenumerant - Vindkollen",
                        f"<p>Ny lead: <b>{email}</b> (kalla: {source})</p>", reply_to=email)



# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class LeadIn(BaseModel):
    """Minimal lead from the hero/footer newsletter forms."""

    email: EmailStr
    name: Optional[str] = None
    municipality: Optional[str] = None
    source: Optional[str] = Field(default="newsletter", max_length=64)
    # Vilken silo besökaren surfade i när den skrev upp sig. Även ett rent
    # nyhetsbrevs-lead är värt mer när vi vet om det är markägare eller närboende.
    segment: Optional[str] = Field(default=None, max_length=32)


AVTALSKOLL_TECHNOLOGIES = ("vind", "sol", "batteri")


class AvtalskollIn(BaseModel):
    """Beställning av avtalskoll (10-punktsgenomgång av arrendeavtal) på /avtalskoll."""

    name: str = Field(min_length=2, max_length=255)
    email: EmailStr
    county: str = Field(min_length=2, max_length=64)
    technology: str
    contract_text: str = Field(default="", max_length=60000)
    sends_pdf: bool = False
    consent: bool
    source_page: Optional[str] = Field(default=None, max_length=64, pattern=r"^[a-z0-9_-]+$")

    @field_validator("name", "county")
    @classmethod
    def _stripped(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2:
            raise ValueError("Fyll i alla obligatoriska fält")
        return v

    @field_validator("technology")
    @classmethod
    def _valid_technology(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in AVTALSKOLL_TECHNOLOGIES:
            raise ValueError("Välj vind, sol eller batteri")
        return v

    @field_validator("consent")
    @classmethod
    def _consent_required(cls, v: bool) -> bool:
        if not v:
            raise ValueError("Vi behöver ditt samtycke för att kunna leverera avtalskollen")
        return v

    @model_validator(mode="after")
    def _text_or_pdf(self):
        if not self.sends_pdf and len(self.contract_text.strip()) < 20:
            raise ValueError("Klistra in avtalstexten eller kryssa i att du skickar avtalet som PDF")
        return self


PROJEKTOR_TECHNOLOGIES = ("vind", "sol", "batteri")


class ProjektorLeadIn(BaseModel):
    """Anmälan från en projektör (vind, sol, batteri) på /for-projektorer."""

    organisation: str = Field(min_length=2, max_length=255)
    email: EmailStr
    name: Optional[str] = Field(default=None, max_length=255)
    phone: Optional[str] = Field(default=None, max_length=32)
    counties: list[str] = Field(min_length=1, max_length=21)
    technologies: list[str] = Field(min_length=1, max_length=3)
    wants_free_first_lead: bool = True
    message: Optional[str] = Field(default=None, max_length=4000)
    consent_contact: bool

    @field_validator("organisation")
    @classmethod
    def _org_stripped(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 2:
            raise ValueError("Ange bolagets namn")
        return v

    @field_validator("counties")
    @classmethod
    def _valid_counties(cls, v: list[str]) -> list[str]:
        out = []
        for c in v:
            c = c.strip()
            if c not in vk_leads.COUNTIES:
                raise ValueError(f"Okänt län: {c}")
            if c not in out:
                out.append(c)
        return out

    @field_validator("technologies")
    @classmethod
    def _valid_technologies(cls, v: list[str]) -> list[str]:
        out = []
        for t in v:
            t = t.strip().lower()
            if t not in PROJEKTOR_TECHNOLOGIES:
                raise ValueError(f"Okänd teknik: {t}")
            if t not in out:
                out.append(t)
        return out

    @field_validator("consent_contact")
    @classmethod
    def _consent_required(cls, v: bool) -> bool:
        if v is not True:
            raise ValueError("Vi får kontakta dig om leads – samtycke krävs")
        return v


class QualifiedLeadIn(BaseModel):
    """Kvalificerat lead från en silo-sida.

    Alla silor postar hit; det är segment + de silo-specifika fälten som skiljer
    dem åt. Fälten är medvetet frivilliga — ett halvifyllt formulär ska aldrig
    tappas bort, det får bara lägre poäng.
    """

    email: EmailStr
    segment: str = Field(max_length=32)
    name: Optional[str] = Field(default=None, max_length=255)
    phone: Optional[str] = Field(default=None, max_length=32)
    county: Optional[str] = Field(default=None, max_length=64)
    municipality: Optional[str] = Field(default=None, max_length=255)
    elarea: Optional[str] = Field(default=None, max_length=8)
    organisation: Optional[str] = Field(default=None, max_length=255)
    role: Optional[str] = Field(default=None, max_length=128)
    property_address: Optional[str] = Field(default=None, max_length=512)
    land_hectares: Optional[int] = Field(default=None, ge=0, le=100000)
    project_stage: Optional[str] = Field(default=None, max_length=32)
    timeframe: Optional[str] = Field(default=None, max_length=16)
    distance_m: Optional[int] = Field(default=None, ge=0, le=20000)
    estimated_compensation_sek: Optional[float] = Field(default=None, ge=0)
    wants_legal_help: Optional[bool] = False
    wants_projector_contact: Optional[bool] = False
    consent_partner_share: Optional[bool] = False
    message: Optional[str] = Field(default=None, max_length=4000)
    source: Optional[str] = Field(default="silo_form", max_length=64)


class LeadReportIn(BaseModel):
    """Enriched lead from the kalkylator funnel — includes calc context."""

    email: EmailStr
    name: Optional[str] = None
    municipality: Optional[str] = None
    property_address: Optional[str] = None
    elarea: Optional[str] = Field(default=None, max_length=8)
    distance_m: Optional[int] = Field(default=None, ge=0, le=20000)
    turbine_height_m: Optional[int] = Field(default=None, ge=50, le=400)
    turbine_count: Optional[int] = Field(default=None, ge=1, le=500)
    estimated_compensation_sek: Optional[float] = Field(default=None, ge=0)
    promille: Optional[float] = Field(default=None, ge=0, le=10)
    source: Optional[str] = Field(default="kalkylator_report", max_length=64)
    # Silo-fälten. Kalkylatorn är sajtens största konverteringsyta, så det är
    # här separationen markägare/närboende måste ske — en markägare som råkar
    # räkna på intäktsdelning är fortfarande ett markägarlead.
    segment: Optional[str] = Field(default=None, max_length=32)
    county: Optional[str] = Field(default=None, max_length=64)
    phone: Optional[str] = Field(default=None, max_length=32)
    land_hectares: Optional[int] = Field(default=None, ge=0, le=100000)
    project_stage: Optional[str] = Field(default=None, max_length=32)
    wants_legal_help: Optional[bool] = False
    wants_projector_contact: Optional[bool] = False
    consent_partner_share: Optional[bool] = False


class PostIn(BaseModel):
    title: str
    content: str
    category: Optional[str] = "Nyheter"


# ---------------------------------------------------------------------------
# Static files
# ---------------------------------------------------------------------------

app.mount("/static", StaticFiles(directory="static"), name="static")


# ---------------------------------------------------------------------------
# Page routes — clean URLs, no .html extensions
# ---------------------------------------------------------------------------


def _serve_static_html(path: str) -> HTMLResponse:
    try:
        with open(path, encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    except FileNotFoundError:
        return HTMLResponse(
            content="<h1>Sidan saknas</h1><p>Försök igen senare.</p>",
            status_code=404,
        )


@app.get("/", response_class=HTMLResponse)
async def index():
    return _serve_static_html("static/index.html")

@app.get("/om-sajten", response_class=HTMLResponse)
async def om_sajten():
    return _serve_static_html("static/om-sajten.html")


@app.get("/integritetspolicy", response_class=HTMLResponse)
async def integritetspolicy():
    return _serve_static_html("static/integritetspolicy.html")


# --- Silo-ingångar ---------------------------------------------------------
# En sida per publik. Allt innehåll och varje CTA på sidan är skrivet för just
# den publiken, och formuläret postar till /api/lead/qualify med rätt segment.


@app.get("/markagare", response_class=HTMLResponse)
async def silo_markagare():
    return _serve_static_html("static/markagare.html")


@app.get("/narboende", response_class=HTMLResponse)
async def silo_narboende():
    return _serve_static_html("static/narboende.html")


@app.get("/bevakning", response_class=HTMLResponse)
async def silo_bevakning():
    return _serve_static_html("static/bevakning.html")


@app.get("/kommun", response_class=HTMLResponse)
async def silo_kommun():
    return _serve_static_html("static/kommun.html")


@app.get("/juridisk-hjalp-arrendeavtal", response_class=HTMLResponse)
async def silo_juridik():
    return _serve_static_html("static/juridisk-hjalp-arrendeavtal.html")
@app.get("/avtalsgranskning-vindkraftsarrende", response_class=HTMLResponse)
async def avtalsgranskning_vindkraftsarrende():
    return _serve_static_html("static/avtalsgranskning-vindkraftsarrende.html")


@app.get("/original-data-rapport-arrende-2026")
async def original_data_rapport():
    # Page withdrawn 2026-11-25: its levels were not backed by collected
    # contracts and contradicted the sourced figures in the calculator.
    return RedirectResponse(url="/arrendekalkylator", status_code=301)

@app.get("/arrendekalkylator", response_class=HTMLResponse)
async def arrendekalkylator():
    return _serve_static_html("static/arrendekalkylator.html")

@app.get("/jamforelse-ersattning-vs-arrende", response_class=HTMLResponse)
async def jamforelse_tool():
    return _serve_static_html("static/jamforelse-ersattning-vs-arrende.html")


@app.get("/kalkylator", response_class=HTMLResponse)
async def calculator():
    return _serve_static_html("static/kalkylator.html")


@app.get("/ersattning-for-vindkraft", response_class=HTMLResponse)
async def ersattning_for_vindkraft():
    return _serve_static_html("static/ersattning-for-vindkraft.html")


@app.get("/kommunersattning-vindkraft-2026", response_class=HTMLResponse)
async def kommunersattning_vindkraft():
    return _serve_static_html("static/kommunersattning-vindkraft-2026.html")

@app.get("/kommun-dashboard", response_class=HTMLResponse)
async def kommun_dashboard():
    return _serve_static_html("static/kommun-dashboard.html")


@app.get("/arrendeavtal-vindkraft", response_class=HTMLResponse)
async def arrendeavtal_vindkraft():
    return _serve_static_html("static/arrendeavtal-vindkraft.html")


@app.get("/salja-vindkraftverk-andelar-elcertifikat", response_class=HTMLResponse)
async def salja_vindkraftverk_andelar_elcertifikat():
    return _serve_static_html("static/salja-vindkraftverk-andelar-elcertifikat.html")

@app.get("/ersattningsmodeller-vindkraft", response_class=HTMLResponse)
async def ersattningsmodeller_vindkraft():
    return _serve_static_html("static/ersattningsmodeller-vindkraft.html")

@app.get("/ersattning-vindkraft", response_class=HTMLResponse)
async def ersattning_vindkraft():
    return _serve_static_html("static/ersattning-vindkraft.html")

@app.get("/fastighetsskatt-vindkraft-2026", response_class=HTMLResponse)
async def fastighetsskatt_vindkraft_2026():
    return _serve_static_html("static/fastighetsskatt-vindkraft-2026.html")


@app.get("/guider/kommunalt-veto-vindkraft", response_class=HTMLResponse)
async def kommunalt_veto_vindkraft():
    return _serve_static_html("static/guider/kommunalt-veto-vindkraft.html")

@app.get("/guider/nackdelar-med-vindkraft", response_class=HTMLResponse)
async def nackdelar_med_vindkraft_root():
    return _serve_static_html("static/nackdelar-med-vindkraft.html")

# Backwards-compatible aliases — some external sites and the old sitemap still
# link to the .html variants. Redirecting/serving keeps them out of the 404 logs
# and preserves any earned SEO equity.
@app.get("/guider/nackdelar-vindkraft-detaljerad-guide.html", response_class=RedirectResponse)
async def nackdelar_vindkraft_detaljerad_guide_html_redirect():
    return RedirectResponse(url="/guider/nackdelar-med-vindkraft", status_code=301)

@app.get("/guider/nackdelar-vindkraft-detaljerad-guide", response_class=RedirectResponse)
async def nackdelar_vindkraft_detaljerad_guide_redirect():
    return RedirectResponse(url="/guider/nackdelar-med-vindkraft", status_code=301)

@app.get("/nackdelar-med-vindkraft", response_class=RedirectResponse)
async def nackdelar_med_vindkraft_root_redirect():
    return RedirectResponse(url="/guider/nackdelar-med-vindkraft", status_code=301)

@app.get("/paverkar-vindkraft-fastighetsvarde", response_class=HTMLResponse)
async def paverkar_vindkraft_fastighetsvarde():
    return _serve_static_html("static/paverkar-vindkraft-fastighetsvarde.html")

@app.get("/fordelar-med-vindkraft", response_class=HTMLResponse)
async def fordelar_med_vindkraft():
    return _serve_static_html("static/fordelar-med-vindkraft.html")

@app.get("/sa-far-du-vindkraft-pa-din-mark", response_class=HTMLResponse)
async def sa_far_du_vindkraft_pa_din_mark():
    return _serve_static_html("static/sa-far-du-vindkraft-pa-din-mark.html")

@app.get("/skatt-vindkraftersattning", response_class=HTMLResponse)
async def skatt_vindkraftersattning():
    return _serve_static_html("static/skatt-vindkraftersattning.html")

@app.get("/guider/bygdepeng-guide-2026", response_class=HTMLResponse)
async def bygdepeng_guide_2026():
    return _serve_static_html("static/guider/bygdepeng-guide-2026.html")


@app.get("/guider/bygga-vindkraftverk-steg-for-steg", response_class=HTMLResponse)
async def bygga_vindkraftverk_steg_for_steg():
    return _serve_static_html("static/guider/bygga-vindkraftverk-steg-for-steg.html")


@app.get("/skillnad-arrende-intaktsdelning", response_class=HTMLResponse)
async def skillnad_arrende_intaktsdelning():
    return _serve_static_html("static/skillnad-arrende-intaktsdelning.html")

@app.get("/guider/guide-ersattning-vindkraft")
async def guide_ersattning_vindkraft():
    return RedirectResponse(url="/guider/vindkraftsersattning-2026", status_code=301)

@app.get("/ersattningsnivaer-region-for-region", response_class=HTMLResponse)
async def ersattningsnivaer_region_for_region():
    return _serve_static_html("static/ersattningsnivaer-region-for-region.html")

@app.get("/blog/fordelar-och-nackdelar-med-vindkraft", response_class=HTMLResponse)
async def fordelar_och_nackdelar_med_vindkraft():
    return _serve_static_html("content/blog/fordelar-och-nackdelar-med-vindkraft.html")


# Backwards-compatible aliases — some external sites and the old sitemap still
# link to the .html variants. Redirecting/serving keeps them out of the 404 logs
# and preserves any earned SEO equity.
@app.get("/kalkylator.html", response_class=HTMLResponse)
async def calculator_html_alias():
    return _serve_static_html("static/kalkylator.html")


@app.get("/ersattning-for-vindkraft.html", response_class=HTMLResponse)
async def ersattning_html_alias():
    return _serve_static_html("static/ersattning-for-vindkraft.html")


# ---------------------------------------------------------------------------
# SEO infrastructure
# ---------------------------------------------------------------------------


@app.get("/intaktsdelning-vindkraft", response_class=HTMLResponse)
async def intaktsdelning_vindkraft():
    return _serve_static_html("static/intaktsdelning-vindkraft.html")

@app.get("/bullerniva-minimiavstand-vindkraft", response_class=HTMLResponse)
async def bullerniva_vindkraft():
    return _serve_static_html("static/bullerniva-minimiavstand-vindkraft.html")

@app.get("/avveckling-och-atervinning-vindkraft", response_class=HTMLResponse)
async def avveckling_vindkraft():
    return _serve_static_html("static/avveckling-och-atervinning-vindkraft.html")

@app.get("/guider/vindkraftsersattning-2026", response_class=HTMLResponse)
async def vindkraftsersattning_guide():
    return _serve_static_html("static/guider/vindkraftsersattning-2026.html")

@app.get("/nio-verkshojder-ersattning", response_class=HTMLResponse)
async def nio_verkshojder_ersattning():
    return _serve_static_html("static/nio-verkshojder-ersattning.html")

@app.get("/sitemap.xml")
async def sitemap():
    return FileResponse("sitemap.xml", media_type="application/xml")


@app.get("/llms.txt")
async def get_llms_txt():
    return FileResponse("static/llms.txt", media_type="text/plain")

@app.get("/robots.txt")
async def robots():
    return FileResponse("static/robots.txt", media_type="text/plain")


@app.get("/favicon.ico")
async def favicon():
    return FileResponse("static/favicon.svg")


# ---------------------------------------------------------------------------
# Lead capture
# ---------------------------------------------------------------------------


def _normalise_email(email: str) -> str:
    return email.strip().lower()


def _non_null(payload: dict, skip=()) -> dict:
    """Fält att skriva vid en upsert.

    Samma e-post kommer ofta tillbaka via flera formulär (kalkylator först,
    silo-formulär sedan). Vid konflikt skriver vi bara de fält som faktiskt har
    ett värde, så att en senare, tunnare inskickning inte nollar tidigare data.
    """
    return {k: v for k, v in payload.items() if k not in skip and v is not None}


@app.post("/api/lead")
async def capture_lead(lead: LeadIn, background: BackgroundTasks):
    """Persist a newsletter signup. Idempotent on email."""
    if not async_session:
        # Without a database we cannot persist; still return ok so the UI
        # behaves consistently in local dev, but flag it in the response.
        return JSONResponse({"status": "ok", "persisted": False})

    email = _normalise_email(lead.email)
    payload = {
        "email": email,
        "name": lead.name,
        "municipality": lead.municipality,
        "source": lead.source or "newsletter",
        "segment": vk_leads.normalise_segment(lead.segment) if lead.segment else None,
    }

    async with async_session() as session:
        stmt = pg_insert(Lead).values(**payload)
        # If the same email comes in again, update the source/name/municipality
        # rather than 500'ing the user. Tomma fält skrivs aldrig över — ett
        # nyhetsbrevsklick får inte radera en tidigare kvalificering.
        stmt = stmt.on_conflict_do_update(
            index_elements=["email"],
            set_=_non_null(payload, skip=("email",)),
        )

        await session.execute(stmt)
        await session.commit()


    background.add_task(_deliver_newsletter, email, lead.source or "newsletter")
    return {"status": "ok", "persisted": True}



@app.post("/api/newsletter/subscribe")
async def subscribe_newsletter(request: Request, background: BackgroundTasks):
    """Lead-magnet-rutorna i artiklarna postar hit.

    inject_forms.py injicerade `<form action="/api/newsletter/subscribe"
    method="POST">` i tre artikelsidor — men rutten fanns aldrig i main.py, så
    varje anmälan därifrån föll på 405 och besökaren fick en webbläsarfelsida.
    Formulären ligger kvar live, så rutten läggs till här i stället för att
    peka om dem: körs inject_forms.py igen fungerar de ändå.

    Kroppen parsas för hand i stället för med FastAPI:s `Form(...)`. Form-
    parametrar drar in `python-multipart`, som inte finns i den här imagen —
    och FastAPI reser det kravet när RUTTEN DEFINIERAS, inte när den anropas,
    så hela appen vägrade starta och sajten gick ner på 502. Formuläret
    skickar `application/x-www-form-urlencoded`, vilket stdlib klarar själv.

    Det här är ett vanligt formulär, inte fetch — svaret måste därför vara en
    redirect till något läsbart, inte JSON.
    """
    raw = (await request.body()).decode("utf-8", errors="replace")
    fields = urllib.parse.parse_qs(raw)
    email = (fields.get("email") or [""])[0]
    source = (fields.get("source") or ["article_inline"])[0]

    clean = _normalise_email(email)
    if not clean or "@" not in clean:
        raise HTTPException(status_code=422, detail="Ogiltig e-postadress")

    if async_session:
        payload = {"email": clean, "source": source or "article_inline"}
        async with async_session() as session:
            stmt = pg_insert(Lead).values(**payload)
            stmt = stmt.on_conflict_do_update(
                index_elements=["email"],
                set_=_non_null(payload, skip=("email",)),
            )
            await session.execute(stmt)
            await session.commit()
        background.add_task(_deliver_newsletter, clean, payload["source"])

    # Rapportsidan är nedtagen — skicka läsaren till de källsatta nivåerna.
    return RedirectResponse(url="/arrendekalkylator", status_code=303)


@app.post("/api/lead/report")
async def capture_lead_report(lead: LeadReportIn, background: BackgroundTasks):
    """Persist an enriched lead from the kalkylator-driven report funnel."""
    if not async_session:
        return JSONResponse({"status": "ok", "persisted": False})

    email = _normalise_email(lead.email)
    payload = {
        "email": email,
        "name": lead.name,
        "municipality": lead.municipality,
        "property_address": lead.property_address,
        "elarea": lead.elarea,
        "distance_m": lead.distance_m,
        "turbine_height_m": lead.turbine_height_m,
        "turbine_count": lead.turbine_count,
        "estimated_compensation_sek": lead.estimated_compensation_sek,
        "promille": lead.promille,
        "source": lead.source or "kalkylator_report",
        # Kalkylatorn räknar på intäktsdelning till boende — den som inte
        # uttryckligen sagt något annat hamnar i närboende-silon.
        "segment": vk_leads.normalise_segment(lead.segment or "narboende"),
        "county": lead.county,
        "phone": lead.phone,
        "land_hectares": lead.land_hectares,
        "project_stage": lead.project_stage,
        "wants_legal_help": lead.wants_legal_help,
        "wants_projector_contact": lead.wants_projector_contact,
        "consent_partner_share": lead.consent_partner_share,
    }
    if not payload["elarea"]:
        payload["elarea"] = vk_leads.elarea_for_county(payload["county"])
    payload["lead_score"], payload["lead_tier"] = vk_leads.score_lead(payload)

    async with async_session() as session:
        stmt = pg_insert(Lead).values(**payload)
        # Keep the most recent calc snapshot for an email — that's what the
        # sales/research team will reach out about.
        stmt = stmt.on_conflict_do_update(
            index_elements=["email"],
            set_=_non_null(payload, skip=("email",)),
        )

        await session.execute(stmt)
        await session.commit()

        # Kalkylatorn är den största konverteringsytan och fångar numera silo,
        # län och samtycke — då ska den matchas som alla andra vägar in.
        stored, proposal_html, auto_partners = await _match_and_stage(session, email)

    background.add_task(_deliver_report, dict(payload), proposal_html)
    for p in auto_partners:
        background.add_task(_send_handover, stored, p, "auto")
    # Passa på att tömma kön av karensatta överlämningar medan vi ändå kör.
    background.add_task(_release_due_handovers)

    return {
        "status": "ok",
        "persisted": True,
        "report": "queued",
        "matched": [p.name for p in auto_partners] or None,
    }


def _push_to_core_leads(payload: dict, score: int) -> str:
    """Registrera lead i core.leads via direkt psycopg2-skrivning mot agentdatabasen.

    Använder hela e-postadressen som domännyckel i core.companies så att varje
    person (inte varje e-postdomän) får en unik rad — avgörande för B2C-leads
    från markägare med gmail/hotmail-adresser.

    Returnerar "ok" | "duplicate" | "no_env" | "error:<Klass>: <meddelande>".
    """
    agent_db_url = os.environ.get("AGENT_DB_URL_SITE_UPDATER")
    if not agent_db_url:
        return "no_env"

    email = payload.get("email", "")
    name = payload.get("name") or email
    source = payload.get("source") or "silo_form"
    is_projektor = payload.get("segment") == "projektor"

    parts = []
    for key, label in [
        ("segment", "segment"),
        ("county", "län"),
        ("municipality", "kommun"),
        ("land_hectares", "ha"),
        ("project_stage", "fas"),
        ("wants_legal_help", "juridik"),
        ("wants_projector_contact", "projektör"),
    ]:
        val = payload.get(key)
        if val not in (None, False, ""):
            parts.append(f"{label}={val}")
    why = f"score={score} " + " ".join(parts) if parts else f"score={score}"
    if is_projektor:
        # Projektören är ett bolag: raden bär organisationen och e-postdomänen.
        name = payload.get("organisation") or name
        why = (
            f"score={score} segment=projektor län={payload.get('county') or ''} "
            f"teknik={payload.get('technologies') or ''} "
            f"gratis_forsta={'ja' if payload.get('wants_free_first_lead') else 'nej'}"
        )

    conn = None
    try:
        import psycopg2
        import psycopg2.extras

        conn = psycopg2.connect(agent_db_url, connect_timeout=10)
        conn.autocommit = True
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as c:
            # Domännyckel = hela e-postadressen (unik per person, inte per domän)
            domain = email.lower()
            if is_projektor:
                domain = domain.rsplit("@", 1)[-1]
            c.execute(
                "SELECT id FROM core.companies WHERE lower(domain) = %s",
                (domain,),
            )
            row = c.fetchone()
            if row:
                company_id = row["id"]
            else:
                c.execute(
                    "INSERT INTO core.companies (name, domain, source, created_by, meta)"
                    " VALUES (%s,%s,%s,'site-updater','{}'::jsonb) RETURNING id",
                    (name, domain, source),
                )
                company_id = c.fetchone()["id"]

            # En lead per person per sajt
            c.execute(
                "SELECT id FROM core.leads WHERE company_id = %s AND source_site = 'vindkollen'",
                (company_id,),
            )
            if c.fetchone():
                return "duplicate"

            c.execute(
                "INSERT INTO core.leads"
                " (company_id, source, source_site, owner_agent, score, created_by, meta)"
                " VALUES (%s,%s,'vindkollen','site-updater',%s,'site-updater',%s::jsonb)",
                (company_id, source, score, json.dumps({"why": why, "email": email})),
            )
            c.execute(
                "INSERT INTO core.contacts (company_id, name, email, role, created_by)"
                " VALUES (%s,%s,%s,%s,'site-updater')",
                (company_id, (payload.get("name") or name) if is_projektor else name, email,
                 "projektör" if is_projektor else "markägare"),
            )
        return "ok"
    except Exception as exc:  # noqa: BLE001 — lokalt lead är redan sparat
        # Postgres-felmeddelanden kan citera värden; ta bara första raden och
        # maska e-postadresser så att inga personuppgifter hamnar i loggen.
        msg = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
        msg = re.sub(r"\S+@\S+", "<email>", msg)
        status = f"error:{type(exc).__name__}: {msg}"[:150]
        print(f"[core-sync] {status}", flush=True)
        return status
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


_core_sync_lock = asyncio.Lock()


_CORE_PAYLOAD_FIELDS = (
    "email", "name", "segment", "source", "county", "municipality", "land_hectares",
    "project_stage", "wants_legal_help", "wants_projector_contact", "organisation",
    "lead_score",
)


def _is_test_clause():
    """Enda definitionen av testrad (stats och core-synk). +test@ = riktig brevlåda för test."""
    return or_(
        func.coalesce(Lead.segment, "") == "test",
        func.lower(Lead.email).like("%@example.com"),
        func.lower(Lead.email).like("%+test@%"),
        func.coalesce(Lead.organisation, "").like("TEST%"),
    )


AVTALSKOLL_GRATIS_TOTALT = 3
AVTALSKOLL_PRIS = 695
_avtalskoll_cache: dict = {"t": 0.0, "antal": 0}


async def _count_avtalskoll_orders(session, exclude_email: Optional[str] = None) -> int:
    """Antal riktiga avtalskoll-beställningar (segment=avtalskoll, inte testrad)."""
    q = select(func.count(Lead.id)).where(Lead.segment == "avtalskoll", ~_is_test_clause())
    if exclude_email:
        q = q.where(Lead.email != exclude_email)
    return (await session.execute(q)).scalar_one() or 0


def _not_test_row():
    return (~_is_test_clause(),)


async def _sync_pending_core_leads() -> None:
    """Synka rader med core_synced_at IS NULL till core.leads (outbox).

    Säker att köra när som helst: kraschar aldrig, och är en no-op utan DB/env.
    Stannar efter första behörighetsfelet (samma fel gäller alla rader).
    """
    if not async_session or not os.environ.get("AGENT_DB_URL_SITE_UPDATER"):
        return
    if _core_sync_lock.locked():
        return
    async with _core_sync_lock:
        try:
            async with async_session() as session:
                rows = (await session.execute(
                    select(Lead)
                    .where(Lead.core_synced_at.is_(None), *_not_test_row())
                    .order_by(Lead.id)
                    .limit(200)
                )).scalars().all()
                for row in rows:
                    payload = {k: getattr(row, k) for k in _CORE_PAYLOAD_FIELDS}
                    status = await run_in_threadpool(
                        _push_to_core_leads, payload, row.lead_score or 0
                    )
                    if status in ("ok", "duplicate"):
                        row.core_synced_at = datetime.utcnow()
                        row.core_sync_error = None
                        await session.commit()
                        continue
                    if status == "no_env":
                        return
                    row.core_sync_error = status.removeprefix("error:")[:255]
                    await session.commit()
                    if "InsufficientPrivilege" in status or "permission denied" in status:
                        return
        except Exception as exc:  # noqa: BLE001 — får aldrig fälla appen
            print(f"[core-sync] sync failed: {type(exc).__name__}", flush=True)


async def _core_sync_loop() -> None:
    """Körs från lifespan: en gång direkt, sedan var 30:e minut."""
    while True:
        try:
            await _sync_pending_core_leads()
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(1800)


@app.post("/api/lead/qualify")
async def capture_qualified_lead(lead: QualifiedLeadIn, background: BackgroundTasks):
    """Ta emot ett kvalificerat lead från en silo-sida.

    Skillnaden mot /api/lead är att vi vet *vem* som skriver: silo, län,
    markareal, var i processen de står och om de vill ha juridisk hjälp eller
    projektörskontakt. Det är den informationen som gör leadet säljbart.
    """
    payload = lead.model_dump()
    payload["email"] = _normalise_email(lead.email)
    payload["segment"] = vk_leads.normalise_segment(lead.segment)
    # Elområde styr både ersättningsnivå och vilken köpare leadet tillhör —
    # härled det från länet när besökaren inte valt själv.
    if not payload.get("elarea"):
        payload["elarea"] = vk_leads.elarea_for_county(payload.get("county"))

    score, tier = vk_leads.score_lead(payload)
    payload["lead_score"] = score
    payload["lead_tier"] = tier

    if not async_session:
        return JSONResponse({"status": "ok", "persisted": False, "segment": payload["segment"]})

    async with async_session() as session:
        stmt = pg_insert(Lead).values(**payload)
        stmt = stmt.on_conflict_do_update(
            index_elements=["email"],
            set_=_non_null(payload, skip=("email",)),
        )
        await session.execute(stmt)
        await session.commit()

        # Matcha mot partnerregistret medan vi ändå har en session. Förslaget
        # följer med i ägarnotisen; utskicket till partnern sker först när
        # länken bekräftats, eller direkt om partnern har auto_send påslaget.
        stored, proposal_html, auto_partners = await _match_and_stage(session, payload["email"])
        mail_data = dict(payload)
        if payload["segment"] == "markagare":
            mail_data["avtalskoll_gratis_kvar"] = max(
                0, AVTALSKOLL_GRATIS_TOTALT - await _count_avtalskoll_orders(session, exclude_email=payload["email"])
            )

    background.add_task(_deliver_qualified, mail_data, score, tier, proposal_html)
    for p in auto_partners:
        background.add_task(_send_handover, stored, p, "auto")
    # Passa på att tömma kön av karensatta överlämningar medan vi ändå kör.
    background.add_task(_release_due_handovers)
    background.add_task(_sync_pending_core_leads)

    return {
        "status": "ok",
        "persisted": True,
        "segment": payload["segment"],
        "elarea": payload.get("elarea"),
        "matched": [p.name for p in auto_partners] or None,
    }


class BevakningIn(BaseModel):
    """Anmälan till bevakning av vindkraftsprojekt i en kommun (/bevakning)."""

    email: EmailStr
    municipality: str = Field(min_length=2, max_length=255)
    project: Optional[str] = Field(default=None, max_length=255)
    property_address: Optional[str] = Field(default=None, max_length=512)
    consent_watch: bool = False

def _deliver_projektor(data: dict, score: int, tier: str):
    """Bekräftelse till projektören + notis till oss. Får aldrig kasta."""
    from html import escape

    try:
        welcome = dict(data)
        welcome["name"] = escape(data.get("name") or "")
        mailer.send_email(
            data["email"],
            "Tack – din projektörsanmälan är mottagen | Vindkollen",
            vk_leads.build_welcome_email_html(welcome),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[projektor] welcome mail failed: {e}")
    try:
        counties = ", ".join(data.get("counties") or [])
        mailer.notify_owner(
            f"[Projektör] {data['organisation']} \u2013 {counties} | Vindkollen".replace("\n", " ")[:250],
            vk_leads.build_projektor_owner_email_html(data, score, tier),
            reply_to=data.get("email"),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[projektor] owner notify failed: {e}")


@app.post("/api/lead/projektor")
async def capture_projektor_lead(lead: ProjektorLeadIn, background: BackgroundTasks):
    """Ta emot en projektörsanmälan (vind, sol, batteri) från /for-projektorer."""
    counties = ", ".join(lead.counties)
    technologies = ", ".join(lead.technologies)
    free = "ja" if lead.wants_free_first_lead else "nej"
    # county är String(64): 21 län ryms inte. Hela listan ligger alltid först i message.
    county = counties if len(counties) <= 64 else f"Flera län ({len(lead.counties)})"
    message = f"Län: {counties}; Teknik: {technologies}; Gratis första lead: {free}"
    if lead.message and lead.message.strip():
        message += "\n\n" + lead.message.strip()

    payload = {
        "email": _normalise_email(lead.email),
        "name": (lead.name or "").strip() or None,
        "phone": (lead.phone or "").strip() or None,
        "organisation": lead.organisation,
        "county": county,
        "role": f"projektör: {technologies}"[:128],
        "segment": "projektor",
        "source": "for_projektorer",
        "consent_partner_share": False,
        "message": message,
    }
    score, tier = vk_leads.score_lead(payload)
    payload["lead_score"] = score
    payload["lead_tier"] = tier

    if not async_session:
        return JSONResponse({"status": "ok", "persisted": False, "segment": "projektor"})

    async with async_session() as session:
        stmt = pg_insert(Lead).values(**payload)
        stmt = stmt.on_conflict_do_update(
            index_elements=["email"],
            set_=_non_null(payload, skip=("email",)),
        ).returning(Lead.id)
        lead_id = (await session.execute(stmt)).scalar_one()
        await session.commit()

    mail_data = dict(payload)
    mail_data.update(
        counties=lead.counties,
        technologies=lead.technologies,
        wants_free_first_lead=lead.wants_free_first_lead,
        consent_contact=True,
        raw_message=(lead.message or "").strip(),
    )
    background.add_task(_deliver_projektor, mail_data, score, tier)
    background.add_task(_sync_pending_core_leads)

    return {"status": "ok", "persisted": True, "id": lead_id, "segment": "projektor"}



def _deliver_avtalskoll(data: dict, score: int, tier: str):
    """Bekräftelse till kunden + ägarnotis med hela beställningen. Får aldrig kasta."""
    try:
        mailer.send_email(
            data["email"],
            "Tack – din avtalskoll är beställd | Vindkollen",
            vk_leads.build_avtalskoll_welcome_email_html(data),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[avtalskoll] welcome mail failed: {e}")
    try:
        mailer.notify_owner(
            f"[Avtalskoll] {data['name']} \u2013 {data['technology']}, {data['county']} | Vindkollen".replace("\n", " ")[:250],
            vk_leads.build_avtalskoll_owner_email_html(data, score, tier),
            reply_to=data.get("email"),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[avtalskoll] owner notify failed: {e}")


@app.post("/api/lead/avtalskoll")
async def capture_avtalskoll_order(lead: AvtalskollIn, background: BackgroundTasks):
    """Ta emot en beställning av avtalskoll (tre första gratis, sedan 695 kr efter leverans)."""
    contract = lead.contract_text.strip()
    message = (
        f"Teknik: {lead.technology}; PDF via mejl: {'ja' if lead.sends_pdf else 'nej'}"
        + ("\n\n" + contract if contract else "")
    )
    email = _normalise_email(lead.email)
    payload = {
        "email": email,
        "name": lead.name,
        "county": lead.county,
        "role": f"avtalskoll: {lead.technology}",
        "segment": "avtalskoll",
        "source": f"avtalskoll_{lead.source_page}"[:64] if lead.source_page else "avtalskoll",
        "consent_partner_share": False,
        "message": message,
    }
    score, tier = vk_leads.score_lead(payload)
    payload["lead_score"] = score
    payload["lead_tier"] = tier

    if not async_session:
        return JSONResponse({"status": "ok", "persisted": False, "segment": "avtalskoll"})

    async with async_session() as session:
        # Gratis om det var en av de tre första riktiga beställningarna (egen tidigare rad räknas inte).
        antal_innan = await _count_avtalskoll_orders(session, exclude_email=email)
        gratis = antal_innan < AVTALSKOLL_GRATIS_TOTALT
        erbjudande = (
            f"Erbjudande: gratis ({antal_innan + 1} av {AVTALSKOLL_GRATIS_TOTALT})"
            if gratis else f"Erbjudande: {AVTALSKOLL_PRIS} kr"
        )
        payload["message"] = f"{erbjudande}; {message}"
        stmt = pg_insert(Lead).values(**payload)
        stmt = stmt.on_conflict_do_update(
            index_elements=["email"],
            set_=_non_null(payload, skip=("email",)),
        ).returning(Lead.id)
        lead_id = (await session.execute(stmt)).scalar_one()
        await session.commit()
    _avtalskoll_cache["t"] = 0.0

    mail_data = dict(payload)
    mail_data.update(technology=lead.technology, sends_pdf=lead.sends_pdf, contract_text=contract, gratis=gratis)
    background.add_task(_deliver_avtalskoll, mail_data, score, tier)
    background.add_task(_sync_pending_core_leads)

    return {"status": "ok", "persisted": True, "id": lead_id, "segment": "avtalskoll", "gratis": gratis}


@app.get("/api/avtalskoll/erbjudande")
async def avtalskoll_erbjudande():
    """Hur många av de tre gratis avtalskollarna som finns kvar (riktiga beställningar, cache 60 s)."""
    import time

    if not async_session:
        return JSONResponse({"error": "unavailable"}, status_code=503)
    if time.monotonic() - _avtalskoll_cache["t"] > 60:
        try:
            async with async_session() as session:
                _avtalskoll_cache.update(antal=await _count_avtalskoll_orders(session), t=time.monotonic())
        except Exception as e:  # noqa: BLE001
            print(f"[avtalskoll] erbjudande count failed: {e}")
            return JSONResponse({"error": "unavailable"}, status_code=503)
    return JSONResponse(
        {"gratis_totalt": AVTALSKOLL_GRATIS_TOTALT,
         "gratis_kvar": max(0, AVTALSKOLL_GRATIS_TOTALT - _avtalskoll_cache["antal"]),
         "pris": AVTALSKOLL_PRIS},
        headers={"Cache-Control": "public, max-age=60"},
    )


def _deliver_bevakning(data: dict) -> None:
    """Bekräftelse till anmälaren + notis till ägaren. Får aldrig kasta."""
    import html as _html

    esc = lambda v: _html.escape(str(v or ""))  # noqa: E731
    try:
        rows = f"<li>Kommun: <b>{esc(data['municipality'])}</b></li>"
        if data.get("project"):
            rows += f"<li>Vindkraftspark/projekt: <b>{esc(data['project'])}</b></li>"
        if data.get("property_address"):
            rows += f"<li>Fastighet/adress: <b>{esc(data['property_address'])}</b></li>"
        mailer.send_email(
            data["email"],
            f"Bevakningen är registrerad – {data['municipality']} | Vindkollen",
            f"""<div style="font-family:Arial,sans-serif;max-width:560px;color:#1e293b;line-height:1.55">
<h2 style="margin:0 0 12px">Din bevakning är registrerad</h2>
<p>Tack för att du anmälde dig. Vi bevakar vindkraftsprojekt i <b>{esc(data['municipality'])}</b> åt dig:</p>
<ul>{rows}</ul>
<p>Vi går igenom offentliga källor löpande, till exempel länsstyrelsens kungörelser och kommunens samråd,
och mejlar dig när vi hittar något som rör nya ansökningar, samråd, beslut eller överklagandetider.
Bevakningen görs manuellt och är inget realtidslarm, så det kan dröja innan vi hör av oss.
Hör vi inget betyder det inte att inget händer – kontrollera gärna kommunens och länsstyrelsens anslagstavlor själv.</p>
<p><b>Så avslutar du:</b> svara på det här mejlet med ordet &quot;avsluta&quot;, eller skriv till
<a href="mailto:info@vindkoll.se">info@vindkoll.se</a>. Vi tar bort din bevakning.</p>
<p style="color:#64748b;font-size:13px">Vindkollen drivs av Adviseo. Bevakningen är gratis i nuläget.
Mer om sajten: <a href="https://vindkoll.se/om-sajten">vindkoll.se/om-sajten</a></p>
</div>""",
            reply_to="info@vindkoll.se",
        )
    except Exception as e:  # noqa: BLE001
        print(f"[bevakning] confirmation mail failed: {e}")
    try:
        mailer.notify_owner(
            f"Ny bevakning – {data['municipality']} | Vindkollen",
            f"<p>Ny bevakningsanmälan: <b>{esc(data['email'])}</b></p><ul>"
            f"<li>Kommun: {esc(data['municipality'])}</li>"
            f"<li>Park/projekt: {esc(data.get('project')) or '–'}</li>"
            f"<li>Fastighet/adress: {esc(data.get('property_address')) or '–'}</li></ul>",
            reply_to=data["email"],
        )
    except Exception as e:  # noqa: BLE001
        print(f"[bevakning] owner mail failed: {e}")


@app.post("/api/bevakning")
async def capture_bevakning(item: BevakningIn, background: BackgroundTasks):
    """Spara en bevakningsanmälan som närboende-lead (source=bevakning)."""
    if not item.consent_watch:
        raise HTTPException(status_code=400, detail="Samtycke till bevakningsmejl krävs.")

    email = _normalise_email(item.email)
    municipality = item.municipality.strip()
    project = (item.project or "").strip() or None
    address = (item.property_address or "").strip() or None
    payload = {
        "email": email,
        "segment": "narboende",
        "source": "bevakning",
        "municipality": municipality,
        "property_address": address,
        "message": f"Bevakning: {project}" if project else None,
        "watch_active": True,
        "watch_municipality": municipality,
        "watch_project": project,
    }
    payload["lead_score"], payload["lead_tier"] = vk_leads.score_lead(payload)

    mail_data = {"email": email, "municipality": municipality, "project": project,
                 "property_address": address}

    if not async_session:
        background.add_task(_deliver_bevakning, mail_data)
        return JSONResponse({"status": "ok", "persisted": False})

    async with async_session() as session:
        stmt = pg_insert(Lead).values(**payload)
        t, ex = Lead.__table__.c, stmt.excluded
        # Befintliga leads behåller sin källa, kommun, adress och övriga data;
        # bara bevakningsfälten sätts. Tomma fält fylls på.
        stmt = stmt.on_conflict_do_update(
            index_elements=["email"],
            set_={
                "watch_active": True,
                "watch_municipality": municipality,
                "watch_project": project,
                "source": func.coalesce(t.source, ex.source),
                "segment": func.coalesce(t.segment, ex.segment),
                "municipality": func.coalesce(t.municipality, ex.municipality),
                "property_address": func.coalesce(t.property_address, ex.property_address),
                "message": func.coalesce(t.message, ex.message),
            },
        )
        await session.execute(stmt)
        await session.commit()

    background.add_task(_deliver_bevakning, mail_data)
    background.add_task(_sync_pending_core_leads)
    return {"status": "ok", "persisted": True}


_MANADER = ["januari", "februari", "mars", "april", "maj", "juni", "juli",
            "augusti", "september", "oktober", "november", "december"]
_FAS_TEXT = {
    "ingen_kontakt": "Ingen kontakt än",
    "kontaktad": "Kontaktad av projektör",
    "forhandlar": "Förhandlar nu",
    "har_avtal": "Har avtal – vill granska",
}


def _lager_rad(county, hectares, stage, source, created_at, wants_projector, consent, tier) -> dict:
    """Anonymiserad rad för markägarlagret – endast icke-identifierande fält."""
    lan = (county or "").strip()
    if lan.lower().endswith(" län"):
        lan = lan[:-4].strip()
    lan = lan or "Ej angivet"
    src = (source or "").lower()
    teknik = "sol" if "sol" in src else "batteri" if "batteri" in src else "vind"
    fas = _FAS_TEXT.get(stage or "", "Ej angiven")
    manad = f"{_MANADER[created_at.month - 1]} {created_at.year}" if created_at else ""
    oppen = bool(wants_projector)
    delar = [lan]
    if hectares is not None:
        delar.append(f"{hectares} ha")
    if fas != "Ej angiven":
        delar.append(fas[0].lower() + fas[1:])
    if oppen:
        delar.append("öppen för projektör")
    if manad:
        delar.append(manad)
    return {
        "lan": lan,
        "hektar": hectares,
        "fas": fas,
        "teknik": teknik,
        "manad": manad,
        "oppen_for_projektor": oppen,
        "samtycke_dela": bool(consent),
        "lead_tier": tier if tier in ("A", "B", "C") else None,
        "text": ", ".join(delar),
    }


@app.get("/api/stats/leads")
async def lead_stats():
    """Real lead counts — no padding, ever.

    This used to add a baseline of 1247 to the true count so the number would
    not "read as embarrassingly low", and the homepage rendered the result as
    "Över 1 250 markägare & närboende" while the real total was 15. That is a
    fabricated statistic on a site whose entire value to a landowner is being
    trustworthy, and it also made our own leadflow unmeasurable. The homepage
    badge is gone; this endpoint reports what the database actually holds and
    feeds scoreboard.py.
    """
    empty_sync = {
        "env_set": bool(os.environ.get("AGENT_DB_URL_SITE_UPDATER")),
        "synced": 0,
        "pending": 0,
        "last_error": None,
    }
    if not async_session:
        return {
            "total": 0, "last_7_days": 0, "test_rows": 0, "by_segment": {}, "test_by_segment": {},
            "by_segment_day": [], "first_at": {}, "last_at": {}, "core_sync": empty_sync,
            "markagare_lager": [],
            "markagare_lager_summa": {"antal": 0, "oppna_for_projektor": 0, "per_lan": {}},
        }

    is_test = _is_test_clause()
    seg = func.coalesce(Lead.segment, "okänt")
    since = datetime.utcnow() - timedelta(days=90)

    async with async_session() as session:
        total = (await session.execute(select(func.count(Lead.id)))).scalar_one() or 0
        last_7_days = (await session.execute(
            select(func.count(Lead.id)).where(
                Lead.created_at >= datetime.utcnow() - timedelta(days=7)
            )
        )).scalar_one() or 0
        test_rows = (await session.execute(
            select(func.count(Lead.id)).where(is_test)
        )).scalar_one() or 0
        seg_rows = (await session.execute(
            select(seg, func.count(Lead.id), func.min(Lead.created_at), func.max(Lead.created_at))
            .where(~is_test).group_by(seg).order_by(seg)
        )).all()
        test_seg_rows = (await session.execute(
            select(seg, func.count(Lead.id)).where(is_test).group_by(seg).order_by(seg)
        )).all()
        day = func.date(Lead.created_at)
        day_rows = (await session.execute(
            select(day, seg, func.count(Lead.id))
            .where(~is_test, Lead.created_at >= since)
            .group_by(day, seg).order_by(day, seg)
        )).all()
        synced = (await session.execute(
            select(func.count(Lead.id)).where(~is_test, Lead.core_synced_at.is_not(None))
        )).scalar_one() or 0
        pending = (await session.execute(
            select(func.count(Lead.id)).where(~is_test, Lead.core_synced_at.is_(None))
        )).scalar_one() or 0
        last_error = (await session.execute(
            select(Lead.core_sync_error)
            .where(Lead.core_sync_error.is_not(None))
            .order_by(Lead.id.desc()).limit(1)
        )).scalar_one_or_none()
        lager_rows = (await session.execute(
            select(
                Lead.county, Lead.land_hectares, Lead.project_stage, Lead.source,
                Lead.created_at, Lead.wants_projector_contact,
                Lead.consent_partner_share, Lead.lead_tier,
            )
            .where(~is_test, Lead.segment == "markagare")
            .order_by(Lead.created_at.desc()).limit(500)
        )).all()

    def _iso(d):
        return d.isoformat() if d else None

    lager = [_lager_rad(*r) for r in lager_rows]
    per_lan: dict = {}
    for r in lager:
        per_lan[r["lan"]] = per_lan.get(r["lan"], 0) + 1

    return {
        "total": total,
        "last_7_days": last_7_days,
        "test_rows": test_rows,
        "by_segment": {r[0]: r[1] for r in seg_rows},
        "test_by_segment": {r[0]: r[1] for r in test_seg_rows},
        "by_segment_day": [{"date": str(r[0]), "segment": r[1], "n": r[2]} for r in day_rows],
        "first_at": {r[0]: _iso(r[2]) for r in seg_rows},
        "last_at": {r[0]: _iso(r[3]) for r in seg_rows},
        "core_sync": {**empty_sync, "synced": synced, "pending": pending, "last_error": last_error},
        "markagare_lager": lager,
        "markagare_lager_summa": {
            "antal": len(lager),
            "oppna_for_projektor": sum(1 for r in lager if r["oppen_for_projektor"]),
            "per_lan": per_lan,
        },
    }


def _require_api_key(request: Request) -> None:
    key = os.environ.get("INTERNAL_API_KEY")
    if not key or request.headers.get("X-API-KEY") != key:
        raise HTTPException(status_code=403, detail="Forbidden")


_EXPORT_FIELDS = (
    "id", "created_at", "segment", "lead_score", "lead_tier", "name", "email", "phone",
    "county", "elarea", "municipality", "organisation", "role", "property_address",
    "land_hectares", "project_stage", "timeframe", "distance_m", "turbine_count",
    "estimated_compensation_sek", "wants_legal_help", "wants_projector_contact",
    "consent_partner_share", "source", "message",
)


@app.get("/api/leads/export")
async def export_leads(
    request: Request,
    segment: Optional[str] = None,
    elarea: Optional[str] = None,
    county: Optional[str] = None,
    min_score: int = 0,
    consented_only: bool = False,
    limit: int = 500,
    format: str = "json",
):
    """Internt uttag av leads per silo och region.

    Det här är verktyget för att sälja regionsexklusivt: filtrera på elområde
    eller län och lämna över just det urvalet till en köpare, utan att två
    köpare får samma lead. `consented_only=true` ger bara de leads som aktivt
    sagt ja till att delas med partner.
    """
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")

    query = select(Lead).order_by(Lead.created_at.desc()).limit(max(1, min(limit, 5000)))
    if segment:
        query = query.where(Lead.segment == vk_leads.normalise_segment(segment))
    if elarea:
        query = query.where(Lead.elarea == elarea.upper())
    if county:
        query = query.where(Lead.county == county)
    if min_score:
        query = query.where(Lead.lead_score >= min_score)
    if consented_only:
        query = query.where(Lead.consent_partner_share.is_(True))

    async with async_session() as session:
        result = await session.execute(query)
        rows = result.scalars().all()

    records = []
    for r in rows:
        rec = {}
        for f in _EXPORT_FIELDS:
            v = getattr(r, f, None)
            rec[f] = v.isoformat() if isinstance(v, datetime) else v
        records.append(rec)

    if format == "csv":
        import csv
        import io

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(_EXPORT_FIELDS), extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
        return PlainTextResponse(buf.getvalue(), media_type="text/csv")

    return {"count": len(records), "leads": records}


@app.get("/api/stats/segments")
async def segment_stats(request: Request):
    """Fördelning per silo, elområde och tier — underlaget för prissättning."""
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")

    async def _grouped(column):
        async with async_session() as session:
            res = await session.execute(
                select(column, func.count(Lead.id)).group_by(column).order_by(func.count(Lead.id).desc())
            )
            return {(k or "okänd"): c for k, c in res.all()}

    return {
        "per_segment": await _grouped(Lead.segment),
        "per_elarea": await _grouped(Lead.elarea),
        "per_county": await _grouped(Lead.county),
        "per_tier": await _grouped(Lead.lead_tier),
    }


# ---------------------------------------------------------------------------
# Partnerregister och överlämning
# ---------------------------------------------------------------------------


class PartnerIn(BaseModel):
    """En köpare. `counties`/`elareas` är kommaseparerade; tom = hela landet."""

    name: str = Field(max_length=255)
    kind: str = Field(max_length=32)
    email: EmailStr
    contact_name: Optional[str] = Field(default=None, max_length=255)
    segments: Optional[str] = Field(default=None, max_length=255)
    counties: Optional[str] = Field(default=None, max_length=512)
    elareas: Optional[str] = Field(default=None, max_length=64)
    min_score: Optional[int] = Field(default=0, ge=0, le=100)
    monthly_cap: Optional[int] = Field(default=None, ge=1, le=10000)
    priority: Optional[int] = Field(default=0)
    exclusive: bool = False
    requires_consent: bool = True
    # "kall" tills ni har avtal — styr om utskicket skrivs som presentation.
    relationship: str = Field(default="kall", max_length=16)
    # Av som standard: ett lead lämnar inte huset utan att du sett det, förrän
    # det finns ett avtal som säger något annat.
    auto_send: bool = False
    active: bool = True
    notes: Optional[str] = None


def _partner_dict(p: Partner) -> dict:
    return {
        "id": p.id, "name": p.name, "kind": p.kind, "email": p.email,
        "contact_name": p.contact_name, "segments": p.segments,
        "counties": p.counties, "elareas": p.elareas, "min_score": p.min_score,
        "monthly_cap": p.monthly_cap, "priority": p.priority,
        "exclusive": p.exclusive, "requires_consent": p.requires_consent,
        "relationship": p.relationship,
        "auto_send": p.auto_send, "active": p.active, "notes": p.notes,
    }


@app.post("/api/partners")
async def create_partner(partner: PartnerIn, request: Request):
    """Lägg upp eller uppdatera en köpare (matchar på namn)."""
    _require_api_key(request)
    if partner.kind not in vk_matching.PARTNER_KINDS:
        raise HTTPException(
            status_code=422,
            detail=f"kind måste vara en av {list(vk_matching.PARTNER_KINDS)}",
        )
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")

    values = partner.model_dump()
    values["email"] = _normalise_email(partner.email)

    async with async_session() as session:
        existing = (await session.execute(
            select(Partner).where(Partner.name == partner.name)
        )).scalar_one_or_none()
        if existing:
            for k, v in values.items():
                setattr(existing, k, v)
            row = existing
        else:
            row = Partner(**values)
            session.add(row)
        await session.commit()
        return {"status": "ok", "partner": _partner_dict(row)}


@app.get("/api/partners")
async def list_partners(request: Request):
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")
    async with async_session() as session:
        rows = (await session.execute(select(Partner).order_by(Partner.name))).scalars().all()
        return {"count": len(rows), "partners": [_partner_dict(p) for p in rows]}


@app.get("/api/leads/{lead_id}/matches")
async def lead_matches(lead_id: int, request: Request):
    """Vem skulle få det här leadet, och varför inte de andra?

    Avvisningsskälen är med med flit: en matchning som uteblir ska gå att
    förklara utan att läsa koden.
    """
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")

    async with async_session() as session:
        lead = (await session.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
        if not lead:
            raise HTTPException(status_code=404, detail="Lead not found")
        matches, rejected = await _match_for_lead(session, lead)
        return {
            "lead": {"id": lead.id, "segment": lead.segment, "county": lead.county,
                     "elarea": lead.elarea, "score": lead.lead_score,
                     "consent": lead.consent_partner_share},
            "matches": [{"id": p.id, "name": p.name, "kind": p.kind,
                         "auto_send": p.auto_send} for p in matches],
            "rejected": [{"name": p.name, "reasons": r} for p, r in rejected],
        }


async def _release_due_handovers() -> list:
    """Skicka de köade överlämningarna vars karenstid gått ut.

    Öppnar egen session, så den kan köras både som bakgrundsuppgift efter ett
    inkommande lead och från /api/handovers/release (t.ex. ett schemalagt jobb).
    Statusen sätts efter utfallet — misslyckas utskicket ligger raden kvar som
    pending och försöks igen nästa gång.
    """
    if not async_session:
        return []

    released = []
    async with async_session() as session:
        due = (await session.execute(
            select(LeadAssignment)
            .where(LeadAssignment.status == "pending",
                   LeadAssignment.release_at <= datetime.utcnow())
            .order_by(LeadAssignment.release_at)
            .limit(100)
        )).scalars().all()

        for a in due:
            lead = (await session.execute(
                select(Lead).where(Lead.id == a.lead_id))).scalar_one_or_none()
            partner = (await session.execute(
                select(Partner).where(Partner.id == a.partner_id))).scalar_one_or_none()
            if not lead or not partner:
                a.status = "failed"
                a.detail = "lead eller partner saknas"
                continue
            # Samtycket kan ha dragits tillbaka under karenstiden.
            if partner.requires_consent and not lead.consent_partner_share:
                a.status = "failed"
                a.detail = "samtycket återkallat under karenstiden"
                continue

            ok, info = _send_handover(lead, partner, "auto-slapp")
            a.status = "sent" if ok else "pending"
            a.approved_by = "auto-slapp"
            if not ok:
                a.detail = info[:500]
            else:
                released.append({"lead_id": lead.id, "partner": partner.name})
        await session.commit()

    if released:
        print(f"[release] {len(released)} köade överlämningar skickade")
    return released


@app.post("/api/handovers/release")
async def release_handovers(request: Request):
    """Släpp köade överlämningar vars karenstid gått ut.

    Körs automatiskt efter varje inkommande lead, men den vägen kräver trafik.
    Peka ett schemalagt jobb hit så släpps kön även under tysta dygn.
    """
    _require_api_key(request)
    released = await _release_due_handovers()
    return {"released": len(released), "handovers": released}


@app.get("/api/handovers/queue")
async def handover_queue(request: Request):
    """Vad ligger och väntar på att släppas, och när."""
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")
    async with async_session() as session:
        rows = (await session.execute(
            select(LeadAssignment, Lead.email, Partner.name)
            .join(Lead, Lead.id == LeadAssignment.lead_id, isouter=True)
            .join(Partner, Partner.id == LeadAssignment.partner_id, isouter=True)
            .where(LeadAssignment.status == "pending")
            .order_by(LeadAssignment.release_at)
        )).all()
        now = datetime.utcnow()
        return {"count": len(rows), "queue": [
            {"lead_id": a.lead_id, "lead_email": email, "partner": pname,
             "release_at": a.release_at.isoformat() if a.release_at else None,
             "forfallen": bool(a.release_at and a.release_at <= now)}
            for a, email, pname in rows]}


def _lead_to_dict(lead) -> dict:
    """Lead-raden som den dict mejlbyggarna vill ha."""
    return {c.name: getattr(lead, c.name) for c in Lead.__table__.columns}


async def _rematch(session, lead, background: BackgroundTasks) -> dict:
    """Kör matchningen på ett lead som redan ligger i databasen.

    Matchningen sker normalt när leadet kommer in, men leads som registrerades
    innan motorn fanns — eller när registret var tomt, eller innan en ny partner
    tecknades — har aldrig matchats. Den här vägen tar dem.
    """
    stored, proposal_html, auto_partners = await _match_and_stage(session, lead.email)
    matches, rejected = await _match_for_lead(session, stored or lead)

    data = _lead_to_dict(stored or lead)
    score = data.get("lead_score") or 0
    tier = data.get("lead_tier") or vk_leads.tier_for_score(score)
    label = vk_leads.segment_label(data.get("segment"))
    region = data.get("county") or data.get("elarea") or "okänd region"

    background.add_task(
        mailer.notify_owner,
        f"[{tier}·{score}] {label} – {region} | Vindkollen (ommatchning)",
        vk_leads.build_owner_email_html(data, score, tier) + proposal_html,
        data.get("email"),
    )
    for p in auto_partners:
        background.add_task(_send_handover, stored, p, "auto")
    # Passa på att tömma kön av karensatta överlämningar medan vi ändå kör.
    background.add_task(_release_due_handovers)

    return {
        "lead_id": (stored or lead).id,
        "email": data.get("email"),
        "segment": data.get("segment"),
        "matches": [p.name for p in matches],
        "auto_sent": [p.name for p in auto_partners],
        "rejected": [{"name": p.name, "reasons": r} for p, r in rejected],
    }


@app.post("/api/leads/{lead_id}/rematch")
async def rematch_lead(lead_id: int, request: Request, background: BackgroundTasks):
    """Matcha ett befintligt lead och mejla förslaget till ägaren."""
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")

    async with async_session() as session:
        lead = (await session.execute(
            select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
        if not lead:
            raise HTTPException(status_code=404, detail="Lead not found")
        return await _rematch(session, lead, background)


@app.post("/api/leads/rematch-backlog")
async def rematch_backlog(request: Request, background: BackgroundTasks,
                          limit: int = 25, min_score: int = 0, send: bool = False):
    """Gå igenom leads som aldrig lämnats vidare och matcha dem.

    Kör den när du tecknat en ny partner: allt som legat och väntat på en köpare
    i just den regionen blir matchningsbart på en gång. Utan `send=true` visar
    den bara vad som skulle hända — börja alltid där.
    """
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")

    async with async_session() as session:
        assigned = select(LeadAssignment.lead_id).where(LeadAssignment.status == "sent")
        rows = (await session.execute(
            select(Lead)
            .where(Lead.id.notin_(assigned), Lead.lead_score >= min_score)
            .order_by(Lead.lead_score.desc().nullslast())
            .limit(max(1, min(limit, 200)))
        )).scalars().all()

        planned, acted = [], []
        for lead in rows:
            if send:
                acted.append(await _rematch(session, lead, background))
                continue
            matches, rejected = await _match_for_lead(session, lead)
            if matches:
                planned.append({
                    "lead_id": lead.id, "email": lead.email, "segment": lead.segment,
                    "county": lead.county, "score": lead.lead_score,
                    "would_match": [p.name for p in matches],
                    "auto_send": [p.name for p in vk_matching.best_per_group(matches)
                                  if p.auto_send],
                })

    if send:
        return {"mode": "skarpt", "count": len(acted), "leads": acted}
    return {
        "mode": "torrkörning",
        "granskade": len(rows),
        "matchningsbara": len(planned),
        "leads": planned,
        "kör_skarpt_med": "?send=true",
    }


def _directory_page(lead, entry: dict, token: str, redan: bool) -> str:
    """Bekräftelsesida för 'lägg till aktör ur katalogen'."""
    tackning = entry.get("counties") or entry.get("elareas") or "hela landet"
    kropp = (f'<p class="done">{entry["name"]} finns redan i registret.</p>' if redan else f"""
      <form method="post" action="/api/katalog/{token}/lagg-till">
        <button type="submit">Lägg till {entry['name']} och skicka leadet</button>
      </form>
      <p class="fine">Aktören läggs till med täckning <b>{tackning}</b> och får även
         framtida leads i samma område. Mejlet går till {entry['email']}.</p>""")
    return f"""<!DOCTYPE html>
<html lang="sv"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<meta name="robots" content="noindex, nofollow"/>
<title>Lägg till aktör | Vindkollen</title>
<style>
  body {{ font-family:-apple-system,Segoe UI,Arial,sans-serif; background:#030712;
         color:#e2e8f0; margin:0; padding:24px; }}
  .card {{ max-width:520px; margin:0 auto; background:#0f172a; border:1px solid #1e293b;
           border-radius:16px; padding:24px; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  .sub {{ color:#94a3b8; font-size:14px; margin-bottom:18px; }}
  .note {{ background:#111827; border:1px solid #1e293b; border-radius:10px;
           padding:12px 14px; font-size:14px; color:#cbd5e1; margin-bottom:18px; }}
  button {{ width:100%; background:#0f766e; color:#fff; border:0; border-radius:10px;
            padding:15px; font-size:16px; font-weight:700; }}
  .fine {{ color:#64748b; font-size:12px; margin-top:12px; }}
  .done {{ color:#34d399; font-weight:600; }}
</style></head>
<body><div class="card">
  <h1>{entry['name']}</h1>
  <div class="sub">{vk_matching.PARTNER_KINDS.get(entry['kind'], {}).get('label', entry['kind'])}
      · {tackning}</div>
  <div class="note">{entry.get('note', '')}</div>
  <div class="sub">Leadet: {lead.name or lead.email} ·
      {vk_leads.segment_label(lead.segment)} · {lead.county or '—'} ·
      {lead.lead_tier or '?'}·{lead.lead_score or 0}</div>
  {kropp}
</div></body></html>"""


@app.get("/katalog/{token}", response_class=HTMLResponse)
async def directory_page(token: str):
    """Bekräftelsesida innan en katalogaktör läggs till. Utan sidoeffekter."""
    parsed = _parse_directory_token(token)
    if not parsed or not async_session:
        return HTMLResponse("<h1>Ogiltig länk</h1>", status_code=404)
    lead_id, entry = parsed
    if not entry.get("email"):
        return HTMLResponse("<h1>Aktören saknar adress i katalogen</h1>", status_code=404)
    name = entry["name"]

    async with async_session() as session:
        lead = (await session.execute(
            select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
        if not lead:
            return HTMLResponse("<h1>Leadet finns inte</h1>", status_code=404)
        redan = (await session.execute(
            select(Partner).where(Partner.name == name))).scalar_one_or_none() is not None

    return HTMLResponse(_directory_page(lead, entry, token, redan))


@app.post("/api/katalog/{token}/lagg-till", response_class=HTMLResponse)
async def directory_add(token: str, background: BackgroundTasks):
    """Lägg till aktören i registret och lämna över leadet.

    Aktören ärver katalogens täckning, så nästa lead i samma område matchar
    automatiskt utan att någon behöver göra något.
    """
    parsed = _parse_directory_token(token)
    if not parsed or not async_session:
        return HTMLResponse("<h1>Ogiltig länk</h1>", status_code=404)
    lead_id, entry = parsed
    if not entry.get("email"):
        return HTMLResponse("<h1>Aktören saknar adress i katalogen</h1>", status_code=404)
    name = entry["name"]

    async with async_session() as session:
        lead = (await session.execute(
            select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
        if not lead:
            return HTMLResponse("<h1>Leadet finns inte</h1>", status_code=404)

        partner = (await session.execute(
            select(Partner).where(Partner.name == name))).scalar_one_or_none()
        if not partner:
            partner = Partner(
                name=entry["name"], kind=entry["kind"],
                email=_normalise_email(entry["email"]),
                counties=entry.get("counties") or None,
                elareas=entry.get("elareas") or None,
                min_score=25, monthly_cap=10, auto_send=True,
                relationship="kall", notes=entry.get("note"),
            )
            session.add(partner)
            await session.flush()

        ok, info = _send_handover(lead, partner, "katalog")
        session.add(LeadAssignment(
            lead_id=lead.id, partner_id=partner.id,
            status="sent" if ok else "failed", approved_by="katalog",
            detail=None if ok else info[:500],
        ))
        await session.commit()
        namn, epost = partner.name, partner.email

    if not ok:
        return HTMLResponse(
            f"<h1>Utskicket misslyckades</h1><p>{info}</p>"
            f"<p>{namn} finns nu i registret — försök igen via samma länk.</p>",
            status_code=502)
    return HTMLResponse(
        f"<div style='font-family:sans-serif;padding:24px'>"
        f"<h1 style='color:#0f766e'>Tillagd och skickad</h1>"
        f"<p>{namn} ({epost}) finns nu i registret och har fått leadet. "
        f"Framtida leads i samma område matchas automatiskt.</p></div>")


@app.get("/api/katalog")
async def directory_list(request: Request):
    """Hela katalogen, för överblick."""
    _require_api_key(request)
    return {"count": len(vk_directory.load()), "aktorer": vk_directory.load()}


async def _bekraftade_adresser(session) -> dict:
    """slug -> bekräftad adress. Bara dessa får användas skarpt."""
    rows = (await session.execute(
        select(DirectoryContact).where(DirectoryContact.status == "bekraftad")
    )).scalars().all()
    return {r.slug: r.email for r in rows if r.email}


@app.post("/api/katalog/hamta-adresser")
async def fetch_directory_contacts(request: Request, limit: int = 8,
                                   force: bool = False):
    """Leta upp kontaktadresser på aktörernas egna sidor.

    Hämtar bolagets egen kontaktsida och plockar ut publicerade adresser på
    samma domän. Resultatet sparas som *förslag* — inget lead skickas dit
    förrän adressen bekräftats.
    """
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")

    import asyncio

    async with async_session() as session:
        befintliga = {r.slug for r in (await session.execute(
            select(DirectoryContact))).scalars().all()} if not force else set()

        att_hamta = [
            e for e in vk_directory.load()
            if not e.get("email") and e.get("url") and _slug(e["name"]) not in befintliga
        ][:max(1, min(limit, 40))]

        resultat = []
        for e in att_hamta:
            slug = _slug(e["name"])
            # Nätanropet är blockerande — kör det utanför event-loopen.
            adress, sida, kandidater = await asyncio.to_thread(
                vk_contacts.hitta_adress, e["url"])

            rad = (await session.execute(
                select(DirectoryContact).where(DirectoryContact.slug == slug)
            )).scalar_one_or_none()
            if not rad:
                rad = DirectoryContact(slug=slug, name=e["name"])
                session.add(rad)
            rad.email = adress
            rad.source_url = sida
            rad.candidates = ",".join(kandidater[:5]) or None
            rad.status = "foreslagen" if adress else "avvisad"

            resultat.append({
                "aktor": e["name"], "hittad": adress,
                "kalla": sida, "ovriga": kandidater[1:4],
                "bekrafta": f"{BASE_URL}/katalog/adress/{_contact_token(slug)}"
                            if adress else None,
            })
        await session.commit()

    hittade = [r for r in resultat if r["hittad"]]
    return {
        "genomsokta": len(resultat),
        "hittade": len(hittade),
        "status": "förslag — bekräfta innan de används skarpt",
        "resultat": resultat,
    }


def _contact_token(slug: str) -> Optional[str]:
    key = os.environ.get("INTERNAL_API_KEY")
    if not key:
        return None
    sig = hmac.new(key.encode(), f"adr:{slug}".encode(), hashlib.sha256).hexdigest()
    return f"{slug}-{sig[:32]}"


def _parse_contact_token(token: str) -> Optional[str]:
    parts = (token or "").split("-")
    if len(parts) != 2:
        return None
    slug = parts[0]
    expected = _contact_token(slug)
    if not expected or not hmac.compare_digest(expected, token):
        return None
    return slug


@app.get("/katalog/adress/{token}", response_class=HTMLResponse)
async def contact_confirm_page(token: str):
    """Bekräftelsesida för en hittad adress. Utan sidoeffekter."""
    slug = _parse_contact_token(token)
    if not slug or not async_session:
        return HTMLResponse("<h1>Ogiltig länk</h1>", status_code=404)

    async with async_session() as session:
        rad = (await session.execute(
            select(DirectoryContact).where(DirectoryContact.slug == slug)
        )).scalar_one_or_none()
    if not rad or not rad.email:
        return HTMLResponse("<h1>Ingen adress att bekräfta</h1>", status_code=404)

    ovriga = [e for e in (rad.candidates or "").split(",") if e and e != rad.email]
    ovriga_html = (f'<div class="sub">Övriga träffar på sidan: {", ".join(ovriga)}</div>'
                   if ovriga else "")

    # Delade domäner ger delade adresser. Nio regionala hushållningssällskap
    # ligger på samma sajt och landar därför på samma centrala adress — då är
    # den regionala uppdelningen borta, och det ska synas innan du bekräftar.
    async with async_session() as session:
        delad = (await session.execute(
            select(DirectoryContact.name).where(
                DirectoryContact.email == rad.email,
                DirectoryContact.slug != rad.slug)
        )).scalars().all()
    delad_html = (
        f'<div style="background:#78350f;border:1px solid #b45309;border-radius:10px;'
        f'padding:12px 14px;margin:12px 0;font-size:13px;color:#fde68a">'
        f'<b>Delad adress.</b> Samma adress föreslås för {len(delad)} andra aktörer '
        f'({", ".join(delad[:3])}{"…" if len(delad) > 3 else ""}). Det är sannolikt en '
        f'central adress, inte den regionala kontakten — leadet når organisationen men '
        f'inte nödvändigtvis rätt kontor. Leta upp det regionala kontorets adress om '
        f'geografin ska betyda något.</div>' if delad else "")
    klar = rad.status == "bekraftad"
    kropp = ('<p class="done">Adressen är redan bekräftad.</p>' if klar else f"""
      <form method="post" action="/api/katalog/adress/{token}/bekrafta">
        <button type="submit">Bekräfta {rad.email}</button>
      </form>
      <p class="fine">Efter bekräftelse kan aktören läggas till i registret och ta
         emot leads i sitt område.</p>""")

    return HTMLResponse(f"""<!DOCTYPE html>
<html lang="sv"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<meta name="robots" content="noindex, nofollow"/>
<title>Bekräfta adress | Vindkollen</title>
<style>
  body {{ font-family:-apple-system,Segoe UI,Arial,sans-serif; background:#030712;
         color:#e2e8f0; margin:0; padding:24px; }}
  .card {{ max-width:520px; margin:0 auto; background:#0f172a; border:1px solid #1e293b;
           border-radius:16px; padding:24px; }}
  h1 {{ font-size:20px; margin:0 0 6px; }}
  .adress {{ font-size:18px; font-weight:700; color:#34d399; margin:12px 0; }}
  .sub {{ color:#94a3b8; font-size:13px; margin-bottom:10px; word-break:break-all; }}
  button {{ width:100%; background:#0f766e; color:#fff; border:0; border-radius:10px;
            padding:15px; font-size:16px; font-weight:700; }}
  .fine {{ color:#64748b; font-size:12px; margin-top:12px; }}
  .done {{ color:#34d399; font-weight:600; }}
  a {{ color:#60a5fa; }}
</style></head>
<body><div class="card">
  <h1>{rad.name}</h1>
  <div class="adress">{rad.email}</div>
  <div class="sub">Hittad på <a href="{rad.source_url}">{rad.source_url}</a></div>
  {ovriga_html}
  {delad_html}
  {kropp}
</div></body></html>""")


@app.post("/api/katalog/adress/{token}/bekrafta", response_class=HTMLResponse)
async def contact_confirm(token: str):
    """Bekräfta adressen. Först nu får den ta emot leads."""
    slug = _parse_contact_token(token)
    if not slug or not async_session:
        return HTMLResponse("<h1>Ogiltig länk</h1>", status_code=404)

    async with async_session() as session:
        rad = (await session.execute(
            select(DirectoryContact).where(DirectoryContact.slug == slug)
        )).scalar_one_or_none()
        if not rad or not rad.email:
            return HTMLResponse("<h1>Ingen adress att bekräfta</h1>", status_code=404)
        rad.status = "bekraftad"
        await session.commit()
        namn, epost = rad.name, rad.email

    return HTMLResponse(
        f"<div style='font-family:sans-serif;padding:24px'>"
        f"<h1 style='color:#0f766e'>Bekräftad</h1>"
        f"<p>{namn} ({epost}) kan nu läggas till i registret och ta emot leads "
        f"i sitt område.</p></div>")


@app.get("/api/katalog/adresser")
async def contact_list(request: Request):
    """Alla hämtade adresser och deras status."""
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")
    async with async_session() as session:
        rows = (await session.execute(
            select(DirectoryContact).order_by(DirectoryContact.name))).scalars().all()
        return {"count": len(rows), "adresser": [
            {"aktor": r.name, "slug": r.slug, "email": r.email, "status": r.status,
             "kalla": r.source_url, "ovriga": r.candidates,
             "bekrafta": f"{BASE_URL}/katalog/adress/{_contact_token(r.slug)}"
                         if r.email and r.status != "bekraftad" else None}
            for r in rows]}


@app.get("/handover/{token}", response_class=HTMLResponse)
async def handover_page(token: str):
    """Bekräftelsesida för en överlämning.

    Medvetet utan sidoeffekter: mejlklienter och säkerhetsskannrar hämtar
    länkar i förväg, och en sådan hämtning får aldrig lämna ut personuppgifter.
    Utskicket sker på POST från knappen här.
    """
    parsed = _parse_handover_token(token)
    if not parsed or not async_session:
        return HTMLResponse("<h1>Ogiltig eller utgången länk</h1>", status_code=404)
    lead_id, partner_id = parsed

    async with async_session() as session:
        lead = (await session.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
        partner = (await session.execute(
            select(Partner).where(Partner.id == partner_id))).scalar_one_or_none()
        if not lead or not partner:
            return HTMLResponse("<h1>Leadet eller partnern finns inte</h1>", status_code=404)
        prior = (await session.execute(
            select(LeadAssignment).where(
                LeadAssignment.lead_id == lead_id,
                LeadAssignment.partner_id == partner_id,
                LeadAssignment.status == "sent",
            ).order_by(LeadAssignment.created_at.desc())
        )).scalars().first()

    return HTMLResponse(vk_matching.build_confirmation_page(
        lead, partner, token, prior.created_at if prior else None))


@app.post("/api/handover/{token}/send", response_class=HTMLResponse)
async def handover_send(token: str):
    """Genomför överlämningen: mejla partnern och logga tilldelningen."""
    parsed = _parse_handover_token(token)
    if not parsed or not async_session:
        return HTMLResponse("<h1>Ogiltig länk</h1>", status_code=404)
    lead_id, partner_id = parsed

    async with async_session() as session:
        lead = (await session.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
        partner = (await session.execute(
            select(Partner).where(Partner.id == partner_id))).scalar_one_or_none()
        if not lead or not partner:
            return HTMLResponse("<h1>Leadet eller partnern finns inte</h1>", status_code=404)

        prior = (await session.execute(
            select(LeadAssignment).where(
                LeadAssignment.lead_id == lead_id,
                LeadAssignment.partner_id == partner_id,
            ).order_by(LeadAssignment.created_at.desc())
        )).scalars().first()

        if prior and prior.status == "sent":
            return HTMLResponse(
                f"<h1>Redan skickat</h1><p>{lead.email} har redan lämnats till "
                f"{partner.name}.</p>", status_code=409)

        ok, info = _send_handover(lead, partner, "manual")
        if prior and prior.status == "pending":
            # Låg i karens bakom rådgivaren — du väljer att skicka nu ändå.
            # Uppdatera raden i stället för att lägga en dubblett.
            prior.status = "sent" if ok else "pending"
            prior.approved_by = "manual"
            prior.detail = None if ok else info[:500]
        else:
            session.add(LeadAssignment(
                lead_id=lead_id, partner_id=partner_id,
                status="sent" if ok else "failed",
                approved_by="manual", detail=None if ok else info[:500],
            ))
        await session.commit()

    if not ok:
        return HTMLResponse(
            f"<h1>Utskicket misslyckades</h1><p>{info}</p>"
            f"<p>Inget har lämnats ut. Försök igen via samma länk.</p>", status_code=502)
    return HTMLResponse(
        f"<div style='font-family:sans-serif;padding:24px'>"
        f"<h1 style='color:#059669'>Skickat</h1>"
        f"<p>{lead.email} är överlämnat till {partner.name} ({partner.email}).</p></div>")


@app.get("/api/assignments")
async def list_assignments(request: Request, limit: int = 200):
    """Vem har fått vad. Underlaget för fakturering och för att kunna svara på
    var en persons uppgifter tagit vägen."""
    _require_api_key(request)
    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")
    async with async_session() as session:
        rows = (await session.execute(
            select(LeadAssignment, Lead.email, Partner.name)
            .join(Lead, Lead.id == LeadAssignment.lead_id, isouter=True)
            .join(Partner, Partner.id == LeadAssignment.partner_id, isouter=True)
            .order_by(LeadAssignment.created_at.desc())
            .limit(max(1, min(limit, 2000)))
        )).all()
        return {"count": len(rows), "assignments": [
            {"id": a.id, "lead_id": a.lead_id, "lead_email": email,
             "partner_id": a.partner_id, "partner": pname, "status": a.status,
             "approved_by": a.approved_by, "detail": a.detail,
             "created_at": a.created_at.isoformat()}
            for a, email, pname in rows]}


# ---------------------------------------------------------------------------
# Editorial posts
# ---------------------------------------------------------------------------


@app.get("/api/posts")
async def get_posts():
    if not async_session:
        return []
    async with async_session() as session:
        result = await session.execute(select(Post).order_by(Post.published_at.desc()))
        posts = result.scalars().all()
        return [
            {
                "title": p.title,
                "content": p.content,
                "category": p.category,
                "date": p.published_at.strftime("%Y-%m-%d"),
            }
            for p in posts
        ]


@app.post("/api/posts")
async def create_post(req: PostIn, request: Request):
    api_key = request.headers.get("X-API-KEY")
    if api_key != os.environ.get("INTERNAL_API_KEY"):
        raise HTTPException(status_code=403)

    if not async_session:
        raise HTTPException(status_code=503, detail="Database not configured")

    async with async_session() as session:
        new_post = Post(title=req.title, content=req.content, category=req.category)
        session.add(new_post)
        await session.commit()
        return {"status": "ok"}


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


@app.get("/healthz", response_class=PlainTextResponse)
async def health():
    return "ok"


# ---------------------------------------------------------------------------

@app.get("/arrendera-ut-mark-till-solceller", response_class=HTMLResponse)
async def arrendera_ut_mark_till_solceller():
    return _serve_static_html("static/arrendera-ut-mark-till-solceller.html")

@app.get("/arrende-vindkraft-vs-solpark", response_class=HTMLResponse)
async def arrende_vindkraft_vs_solpark():
    return _serve_static_html("static/arrende-vindkraft-vs-solpark.html")

@app.get("/bygdepeng-vindkraft-regler-2026", response_class=HTMLResponse)
async def bygdepeng_vindkraft_regler_2026():
    return _serve_static_html("static/bygdepeng-vindkraft-regler-2026.html")

@app.get("/havsbaserad-vindkraft-ersattning", response_class=HTMLResponse)
async def havsbaserad_vindkraft_ersattning():
    return _serve_static_html("static/havsbaserad-vindkraft-ersattning.html")

@app.get("/kopa-andelar-i-vindkraft-2026", response_class=HTMLResponse)
async def kopa_andelar_i_vindkraft_2026():
    return _serve_static_html("static/kopa-andelar-i-vindkraft-2026.html")

@app.get("/kommunersattning-kalkylator", response_class=HTMLResponse)
async def kommunersattning_kalkylator():
    return _serve_static_html("static/kommunersattning-kalkylator.html")

@app.get("/guider/bygdepeng-och-kommunersattning-2026", response_class=HTMLResponse)
async def bygdepeng_och_kommunersattning_2026():
    return _serve_static_html("static/guider/bygdepeng-och-kommunersattning-2026.html")

@app.get("/ratt-till-inlosen-fastighet-vindkraft", response_class=HTMLResponse)
async def ratt_till_inlosen_fastighet_vindkraft():
    return _serve_static_html("static/ratt-till-inlosen-fastighet-vindkraft.html")

@app.get("/for-byraer", response_class=HTMLResponse)
async def for_byraer():
    return _serve_static_html("static/for-byraer.html")


@app.get("/for-projektorer", response_class=HTMLResponse)
async def for_projektorer():
    """B2B-landning för projektörer (vind, sol, batteri): vad ett markägarlead innehåller och pilotpriserna."""
    return _serve_static_html("static/for-projektorer.html")


@app.get("/avtalskoll", response_class=HTMLResponse)
async def avtalskoll():
    """Beställningsbar avtalskoll för markägare: 10-punktsgenomgång, tre första gratis, sedan 695 kr efter leverans."""
    return _serve_static_html("static/avtalskoll.html")


@app.get("/avtalskoll/exempel", response_class=HTMLResponse)
async def avtalskoll_exempel():
    """Fiktivt exempel på en levererad avtalskoll."""
    return _serve_static_html("static/avtalskoll-exempel.html")


@app.get("/avtalskoll/exempel/", include_in_schema=False)
async def avtalskoll_exempel_slash():
    return RedirectResponse("/avtalskoll/exempel", status_code=301)


# Catch-all for HTML pages
# ---------------------------------------------------------------------------
# IMPORTANT: This MUST stay last — FastAPI matches routes in registration
# order. Originally added by AgentSim (commit c8c82d9) so daily-generated
# article pages dropped into static/ or content/ become reachable without
# needing an explicit route per file.



@app.get("/guider", response_class=RedirectResponse)
async def redirect_guider():
    return RedirectResponse(url="/", status_code=301)

@app.get("/guider/", response_class=RedirectResponse)
async def redirect_guider_slash():
    return RedirectResponse(url="/", status_code=301)

@app.get("/arrendera-ut-mark-for-vindkraftverk", response_class=HTMLResponse)
@app.get("/{path:path}", response_class=HTMLResponse)
async def serve_page(path: str):
    """Serve any .html file from static/ or content/ directories."""
    # Reject obviously invalid paths (e.g. ones containing ".." for traversal).
    if ".." in path or path.startswith("/"):
        raise HTTPException(status_code=404)

    candidates = [
        f"static/{path}",
        f"static/{path}.html",
        f"content/{path}",
        f"content/{path}.html",
    ]
    for filepath in candidates:
        if os.path.isfile(filepath):
            with open(filepath, encoding="utf-8") as f:
                return HTMLResponse(content=f.read())
    return HTMLResponse(
        content=(
            "<h1>404 – Sidan hittades inte</h1>"
            "<p><a href='/'>Tillbaka till startsidan</a></p>"
        ),
        status_code=404,
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
