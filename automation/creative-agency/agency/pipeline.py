"""The agency's stages as idempotent, resumable database transitions.

    plan ─▶ (product shot) ─▶ develop ─▶ produce ─▶ qc ─▶ (schedule) ─▶ publish
             ▲  copy fails ──────────┘│
             └──────── image fails ───┘ (back to produce)

Each tick claims one unit of work with a row lock and a lease, does it, and
commits. n8n calls the ticks on a schedule; a tick that dies leaves its lease
to expire and the next tick resumes from the last committed state.
"""

from __future__ import annotations

import json
import random
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from psycopg.types.json import Jsonb

from . import memory, productshot
from .budget import BudgetExceeded, release_visual, reserve_visual
from .catalogue import (
    Catalogue,
    CatalogueError,
    Product,
    choose_products,
    spotlight_indexes,
)
from .config import IMAGE_MODELS, SAST, Env
from .db import Database
from .imagegen import FalClient, GenerationError, is_account_blocked
from .llm import LLM, Image, LLMError
from .news import NewsError, NewsFeed
from .prompts import PROMPT_VERSION, usable_fact_ids
from .qc import (
    QCResult,
    check_asset,
    check_copy,
    check_reassurance,
    check_repetition,
    stale_facts,
)
from .render import RenderError, render
from .schemas import (
    ArtBrief,
    CampaignPlan,
    ConceptSet,
    DirectorReview,
    ShotCheck,
    TopicalPick,
    VisionReview,
)
from .storage import Storage

LEASE = timedelta(minutes=20)
JOB_TIMEOUT = timedelta(minutes=30)
MIN_CLARITY = 7  # the director's clarity score a concept needs to be made
PILLAR_MIX = {"brand": 5, "product": 3, "educational": 3, "commercial": 3}


@dataclass
class Ctx:
    db: Database
    env: Env
    llm: LLM
    fal: FalClient | None
    storage: Storage
    now: Callable[[], datetime] = field(default=lambda: datetime.now(SAST))
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    poll_seconds: float = 120.0
    poll_interval: float = 4.0
    fetch_page: Callable[[str], str] | None = None  # fact re-verification transport (tests inject)
    catalogue: Catalogue | None = None  # live store; None disables product spotlights
    news: NewsFeed | None = None  # SA headlines; None makes topical posts ordinary ones

    def log(self, stage: str, level: str, message: str, data: dict | None = None, conn=None) -> None:
        self.db.event(stage, level, message, data, run_id=self.run_id, conn=conn)


# =============================================================================
# Planning
# =============================================================================

def week_monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def slot_times(week_start: date, publish_times: list[str]) -> list[datetime]:
    slots = []
    for day in range(7):
        for t in publish_times:
            hh, mm = (int(x) for x in t.split(":"))
            slots.append(datetime(week_start.year, week_start.month, week_start.day, hh, mm, tzinfo=SAST)
                         + timedelta(days=day))
    return sorted(slots)


def ensure_planned(ctx: Ctx, horizon_days: int = 8) -> list[dict]:
    """Plan every week that starts within the horizon and has no campaign,
    including the current week (future slots only)."""
    today = ctx.now().date()
    planned = []
    week = week_monday(today)
    while week <= today + timedelta(days=horizon_days):
        if not ctx.db.one("SELECT id FROM campaigns WHERE week_start = %s", (week,)):
            planned.append(plan_week(ctx, week))
        week += timedelta(days=7)
    filled = fill_spotlight_slots(ctx)
    if filled:
        planned.append({"spotlights_added": filled})
    topical = mark_topical(ctx)
    if topical:
        planned.append({"topical_marked": topical})
    return planned


def mark_topical(ctx: Ctx) -> list[dict]:
    """Tag `topical_per_week` posts per planned week as topical. Only posts not
    yet in development qualify, never a product spotlight, and only far enough
    ahead that the story can be chosen fresh and still be approved in time."""
    settings = ctx.db.settings()
    per_week = int(settings["topical_per_week"])
    if not per_week:
        return []
    earliest = ctx.now() + timedelta(hours=int(settings["topical_lead_hours"]))
    marked = []
    for camp in ctx.db.query("SELECT * FROM campaigns WHERE week_start >= %s ORDER BY week_start",
                             (week_monday(ctx.now().date()),)):
        have = ctx.db.one("SELECT count(*) AS n FROM assignments WHERE campaign_id = %s AND topical IS NOT NULL",
                          (camp["id"],))["n"]
        if have >= per_week:
            continue
        eligible = ctx.db.query(
            """SELECT id, slot_at FROM assignments
               WHERE campaign_id = %s AND topical IS NULL AND product IS NULL AND status = 'new'
                 AND locked_at IS NULL AND attempts = 0 AND slot_at > %s ORDER BY slot_at""",
            (camp["id"], earliest))
        rng = random.Random(f"topical:{camp['week_start'].isoformat()}")
        for row in rng.sample(eligible, min(per_week - have, len(eligible))):
            done = ctx.db.one(
                """UPDATE assignments SET topical = '{}'::jsonb, updated_at = now()
                   WHERE id = %s AND topical IS NULL AND status = 'new' AND locked_at IS NULL RETURNING id""",
                (row["id"],))
            if done:
                marked.append({"assignment_id": row["id"], "slot_at": row["slot_at"].isoformat()})
                ctx.log("plan", "info", f"assignment {row['id']} will be a topical post", {"assignment_id": row["id"]})
    return marked


def research_topical(ctx: Ctx, a: dict) -> dict:
    """Choose this week's story for a topical post, or record why none fits;
    with none, the post is made as an ordinary one."""
    pick: dict
    if ctx.news is None:
        pick = {"none": "no news feed configured"}
    else:
        try:
            headlines = ctx.news.headlines(ctx.now())
        except NewsError as exc:
            ctx.log("develop", "warn", f"news unreachable; assignment {a['id']} made as an ordinary post: {exc}")
            headlines = []
        if not headlines:
            pick = {"none": "no headlines available"}
        else:
            camp = ctx.db.one("SELECT name, proposition FROM campaigns WHERE id = %s", (a["campaign_id"],))
            used = [r["story"] for r in ctx.db.query(
                """SELECT topical->>'story' AS story FROM assignments WHERE topical ? 'story' AND id <> %s
                   ORDER BY slot_at DESC LIMIT 8""", (a["id"],))]
            listing = "\n".join(f"- [{h.section}] {h.title} ({h.source})" for h in headlines)
            result = ctx.llm.run("news_editor", TopicalPick, (
                f"## The post\nPublishes {a['slot_at'].astimezone(SAST):%A %d %B, %H:%M} SAST. Pillar: {a['pillar']}. "
                f"Angle: {a['angle']}\nThis week's campaign: {camp['name']}: {camp['proposition']}\n\n"
                + (("## Stories already used (do not repeat)\n" + "\n".join(f"- {u}" for u in used) + "\n\n")
                   if used else "")
                + f"## This week's South African headlines\n{listing}\n"), ref=f"assignment:{a['id']}:news")
            pick = result.model_dump() if result.suitable and result.story.strip() else {"none": result.reason}
    pick["checked_at"] = ctx.now().isoformat()
    ctx.db.execute("UPDATE assignments SET topical = %s, updated_at = now() WHERE id = %s", (Jsonb(pick), a["id"]))
    ctx.log("develop", "info", f"assignment {a['id']} topical: " + (pick.get("story") or f"none ({pick['none']})"),
            {"assignment_id": a["id"]})
    return pick


def plan_week(ctx: Ctx, week_start: date) -> dict:
    existing = ctx.db.one("SELECT * FROM campaigns WHERE week_start = %s", (week_start,))
    if existing:
        return {"campaign_id": existing["id"], "week_start": str(week_start), "created": False}
    settings = ctx.db.settings()
    slots = [s for s in slot_times(week_start, settings["publish_times"]) if s > ctx.now() + timedelta(hours=2)]
    if not slots:
        return {"week_start": str(week_start), "created": False, "reason": "no future slots"}

    n = len(slot_times(week_start, settings["publish_times"]))
    spotlights = plan_spotlights(ctx, week_start, n, settings)
    user = (
        f"Plan the campaign for the week starting Monday {week_start:%d %B %Y}.\n"
        f"Publishing slots this week: {n} ({', '.join(settings['publish_times'])} SAST daily). "
        f"Plan exactly {n} assignments, slot_index 0..{n - 1}.\n\n"
        f"{_spotlight_brief(spotlights)}"
        f"{memory.brief_for_strategist(ctx.db)}"
    )
    plan: CampaignPlan | None = None
    problems: list[str] = []
    for _ in range(2):
        candidate = ctx.llm.run("strategist", CampaignPlan, user + (
            "\n\nYour previous plan was invalid: " + "; ".join(problems) if problems else ""), ref=f"plan:{week_start}")
        problems = validate_plan(candidate, n, set(spotlights))
        if not problems:
            plan = candidate
            break
    if plan is None:
        ctx.log("plan", "alert", f"strategist produced no valid plan for {week_start}", {"problems": problems})
        raise RuntimeError(f"invalid plan: {problems}")

    all_slots = slot_times(week_start, settings["publish_times"])
    with ctx.db.tx() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('agency-plan'))")
        if conn.execute("SELECT 1 FROM campaigns WHERE week_start = %s", (week_start,)).fetchone():
            return {"week_start": str(week_start), "created": False}
        camp = conn.execute(
            """INSERT INTO campaigns (week_start, name, proposition, insight, brief, prompt_version)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
            (week_start, plan.name, plan.proposition, plan.insight, Jsonb(plan.model_dump()), PROMPT_VERSION),
        ).fetchone()
        created = 0
        for a in sorted(plan.assignments, key=lambda x: x.slot_index):
            slot = all_slots[a.slot_index]
            if slot not in slots:
                if a.slot_index in spotlights:
                    ctx.log("plan", "info", f"spotlight slot {a.slot_index} already past; "
                            f"{spotlights[a.slot_index].display_title} not used", conn=conn)
                continue  # already in the past
            product = spotlights.get(a.slot_index)
            row = conn.execute(
                """INSERT INTO assignments (campaign_id, slot_at, pillar, angle, audience, product)
                   VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (slot_at) DO NOTHING RETURNING id""",
                (camp["id"], slot, a.pillar, a.angle + (f" [facts: {', '.join(a.fact_ids)}]" if a.fact_ids else ""),
                 a.audience, Jsonb({**product.as_dict(), "fetched_at": ctx.now().isoformat()}) if product else None),
            ).fetchone()
            conn.execute("INSERT INTO schedule (slot_at) VALUES (%s) ON CONFLICT DO NOTHING", (slot,))
            created += bool(row)
        ctx.log("plan", "info", f"planned {plan.name!r} for {week_start}: {created} assignments",
                {"campaign_id": camp["id"]}, conn=conn)
    return {"campaign_id": camp["id"], "week_start": str(week_start), "created": True, "assignments": created,
            "name": plan.name, "proposition": plan.proposition,
            "spotlights": [f"{p.display_title} ({p.price_label})" for _, p in sorted(spotlights.items())]}


def plan_spotlights(ctx: Ctx, week_start: date, n: int, settings: dict) -> dict[int, Product]:
    """Choose which slots promote a real product, and which product.

    One spotlight every `spotlight_gap_min`..`spotlight_gap_max` posts at
    random, continuing last week's rhythm. Seeded by the week, so a retried
    plan picks the same slots. No catalogue (or an unreachable store) means
    no spotlights this week — planning never blocks on the store."""
    if ctx.catalogue is None:
        return {}
    week_dt = datetime(week_start.year, week_start.month, week_start.day, tzinfo=SAST)
    rng = random.Random(f"spotlights:{week_start.isoformat()}")
    if settings["spotlight_times"]:
        fixed = set(settings["spotlight_times"])
        indexes = [i for i, s in enumerate(slot_times(week_start, settings["publish_times"]))
                   if f"{s:%H:%M}" in fixed]
    else:
        gap_min, gap_max = int(settings["spotlight_gap_min"]), int(settings["spotlight_gap_max"])
        last = ctx.db.one("SELECT max(slot_at) AS at FROM assignments WHERE product IS NOT NULL AND slot_at < %s",
                          (week_dt,))
        if last and last["at"]:
            since = ctx.db.one("SELECT count(*) AS n FROM assignments WHERE slot_at > %s AND slot_at < %s",
                               (last["at"], week_dt))["n"]
        else:
            since = gap_min - 1  # first ever: a spotlight lands early in the week
        indexes = spotlight_indexes(n, since, rng, gap_min, gap_max)
    if not indexes:
        return {}
    return dict(zip(indexes, _pick_products(ctx, len(indexes), rng, week_dt)))


def _pick_products(ctx: Ctx, n: int, rng: random.Random, before: datetime) -> list[Product]:
    """n products to spotlight, avoiding those used in the 8 weeks before
    `before`; empty when the store is unreachable."""
    recent = ctx.db.query(
        """SELECT product->>'handle' AS handle, product->>'brand' AS brand FROM assignments
           WHERE product IS NOT NULL AND status <> 'cancelled' AND slot_at > %s ORDER BY slot_at""",
        (before - timedelta(days=56),))
    try:
        candidates = ctx.catalogue.all()
    except CatalogueError as exc:
        ctx.log("plan", "warn", f"store unreachable; no product spotlights this week: {exc}")
        return []
    # A product whose photo could not be cleaned is never spotlighted.
    unusable = {r["handle"] for r in ctx.db.query(
        "SELECT handle FROM product_shots WHERE status IN ('rejected', 'failed')")}
    return choose_products(candidates, n, {r["handle"] for r in recent} | unusable, rng,
                           [r["brand"] for r in recent])


def fill_spotlight_slots(ctx: Ctx) -> list[dict]:
    """Give already-planned weeks a spotlight at every future `spotlight_times`
    slot that has none, so changing the setting takes effect now rather than
    from the next unplanned week. The angle is templated from the campaign's
    proposition (no strategist call). A cancelled assignment at that time is
    revived, because slot_at is unique; its old concepts are retired."""
    settings = ctx.db.settings()
    if ctx.catalogue is None or not settings["spotlight_times"]:
        return []
    fixed = set(settings["spotlight_times"]) & set(settings["publish_times"])
    cutoff = ctx.now() + timedelta(hours=2)
    filled = []
    for camp in ctx.db.query("SELECT * FROM campaigns WHERE week_start >= %s ORDER BY week_start",
                             (week_monday(ctx.now().date()),)):
        slots = [s for s in slot_times(camp["week_start"], settings["publish_times"])
                 if s > cutoff and f"{s:%H:%M}" in fixed]
        taken = {r["slot_at"] for r in ctx.db.query(
            "SELECT slot_at FROM assignments WHERE slot_at = ANY(%s) AND status <> 'cancelled'", (slots,))}
        open_slots = [s for s in slots if s not in taken]
        if not open_slots:
            continue
        rng = random.Random(f"spotlights:{camp['week_start'].isoformat()}:fill")
        products = _pick_products(ctx, len(open_slots), rng, ctx.now())
        with ctx.db.tx() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('agency-plan'))")
            for slot, p in zip(open_slots, products):
                angle = (f"Who buys the {p.display_title} and why now; show it as proof of this week's "
                         f"proposition: {camp['proposition']}")
                audience = "people who run a printer at the office or at home"
                product = Jsonb({**p.as_dict(), "fetched_at": ctx.now().isoformat()})
                row = conn.execute(
                    """UPDATE assignments SET campaign_id = %s, pillar = 'product', angle = %s, audience = %s,
                              product = %s, status = 'new', attempts = 0, locked_by = NULL, locked_at = NULL,
                              last_error = NULL, updated_at = now()
                       WHERE slot_at = %s AND status = 'cancelled' RETURNING id""",
                    (camp["id"], angle, audience, product, slot)).fetchone()
                if row:
                    conn.execute(
                        """UPDATE concepts SET status = 'rejected', rejection = coalesce(rejection, %s)
                           WHERE assignment_id = %s AND status <> 'rejected'""",
                        ("slot re-planned as a product spotlight", row["id"]))
                else:
                    row = conn.execute(
                        """INSERT INTO assignments (campaign_id, slot_at, pillar, angle, audience, product)
                           VALUES (%s, %s, 'product', %s, %s, %s) ON CONFLICT (slot_at) DO NOTHING RETURNING id""",
                        (camp["id"], slot, angle, audience, product)).fetchone()
                conn.execute("INSERT INTO schedule (slot_at) VALUES (%s) ON CONFLICT DO NOTHING", (slot,))
                if row:
                    filled.append({"assignment_id": row["id"], "slot_at": slot.isoformat(),
                                   "product": f"{p.display_title} ({p.price_label})"})
            ctx.log("plan", "info", f"added {len(products)} spotlight slots to campaign {camp['id']}",
                    {"campaign_id": camp["id"]}, conn=conn)
    return filled


def _spotlight_brief(spotlights: dict[int, Product]) -> str:
    if not spotlights:
        return ""
    lines = ["## Product spotlights (fixed — plan these slots around them)",
             "These slots promote one real product from the store. Give each pillar `product` and an angle about "
             "that product and who buys it. Use pillar `product` for no other slot.", ""]
    lines += [f"- slot_index {i}: {p.display_title} — {p.eyebrow.lower()} ({p.brand}), {p.price_label}"
              for i, p in sorted(spotlights.items())]
    return "\n".join(lines) + "\n\n"


def validate_plan(plan: CampaignPlan, n: int, spotlight_slots: set[int] | None = None) -> list[str]:
    problems = []
    idx = sorted(a.slot_index for a in plan.assignments)
    if idx != list(range(n)):
        problems.append(f"slot_index must be exactly 0..{n - 1}, got {idx}")
    counts: dict[str, int] = {}
    for a in plan.assignments:
        counts[a.pillar] = counts.get(a.pillar, 0) + 1
        bad = set(a.fact_ids) - usable_fact_ids()
        if bad:
            problems.append(f"slot {a.slot_index} cites unknown/restricted facts {sorted(bad)}")
    if spotlight_slots:
        product_slots = {a.slot_index for a in plan.assignments if a.pillar == "product"}
        if product_slots != spotlight_slots:
            problems.append(f"pillar 'product' must be used exactly at slots {sorted(spotlight_slots)}, "
                            f"got {sorted(product_slots)}")
        need = ({"brand": 4, "educational": 2, "commercial": 2} if n - len(spotlight_slots) >= 8
                else {"brand": 1, "educational": 1, "commercial": 1})
        if n == 14 and any(counts.get(k, 0) < v for k, v in need.items()):
            problems.append(f"need at least {need}; got {counts}")
    elif n == 14 and counts != PILLAR_MIX:
        problems.append(f"pillar mix must be {PILLAR_MIX}, got {counts}")
    return problems


# =============================================================================
# Claiming work
# =============================================================================

def claim(ctx: Ctx, statuses: tuple[str, ...], extra_sql: str = "", extra_params: tuple = ()) -> dict | None:
    """Lease the earliest-due assignment in one of `statuses`."""
    with ctx.db.tx() as conn:
        row = conn.execute(
            f"""SELECT * FROM assignments
                WHERE status = ANY(%s) AND slot_at > %s
                  AND (locked_at IS NULL OR locked_at < %s) {extra_sql}
                ORDER BY slot_at LIMIT 1 FOR UPDATE SKIP LOCKED""",
            (list(statuses), ctx.now(), ctx.now() - LEASE, *extra_params),
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE assignments SET locked_by = %s, locked_at = %s WHERE id = %s",
                     (ctx.run_id, ctx.now(), row["id"]))
        return row


def release(ctx: Ctx, assignment_id: int, status: str | None = None, error: str | None = None,
            attempts_inc: int = 0) -> None:
    ctx.db.execute(
        """UPDATE assignments SET locked_by = NULL, locked_at = NULL,
               status = coalesce(%s, status), last_error = %s, attempts = attempts + %s, updated_at = now()
           WHERE id = %s AND locked_by = %s""",
        (status, error, attempts_inc, assignment_id, ctx.run_id),
    )


# =============================================================================
# Product shots: the real cartridge, without the supplier's box or name
# =============================================================================

def prepare_shots(ctx: Ctx) -> dict:
    """Make sure the next spotlight's product has a clean photo before any
    copy is written for it; swap the product if its photo cannot be cleaned."""
    a = claim(ctx, ("new",), """AND product IS NOT NULL AND NOT EXISTS (SELECT 1 FROM product_shots s
                                   WHERE s.handle = assignments.product->>'handle' AND s.status = 'ready')""")
    if not a:
        return {"status": "idle"}
    try:
        return _prepare_shot(ctx, a)
    except Exception as exc:
        release(ctx, a["id"], None, f"unexpected: {exc}")
        raise


def _prepare_shot(ctx: Ctx, a: dict, swap: bool = True) -> dict:
    """With swap=False (retrofitting an ad that already exists) an unusable
    photo is reported as {"status": "unusable"} instead of changing the product."""
    handle = a["product"]["handle"]
    shot = ctx.db.one("SELECT * FROM product_shots WHERE handle = %s", (handle,))
    if shot and shot["status"] == "ready":
        return {"status": "shot_ready", "handle": handle, "asset": shot["asset"]}
    if shot and shot["status"] in ("rejected", "failed"):
        return _unusable(ctx, a, shot["reason"] or shot["status"], swap)
    if shot is None:
        source = a["product"].get("image_url") or ""
        if not source and ctx.catalogue is not None:
            try:
                live = ctx.catalogue.get(handle)
            except CatalogueError as exc:
                release(ctx, a["id"], None, f"store unreachable: {exc}")
                return {"status": "provider_retry"}
            source = live.image_url if live else ""
        if not source:
            ctx.db.execute("""INSERT INTO product_shots (handle, status, reason) VALUES (%s, 'failed', %s)
                              ON CONFLICT (handle) DO NOTHING""", (handle, "the store has no photo"))
            return _unusable(ctx, a, "the store has no photo", swap)
        if ctx.fal is None:
            release(ctx, a["id"], None, "FAL_KEY not configured; cannot prepare the product shot")
            return {"status": "no_provider"}
        try:
            with ctx.db.tx() as conn:
                reserve_visual(conn, settings=ctx.db.settings(), assignment_id=a["id"], job_ref=f"shot:{handle}",
                               provider="fal", model=productshot.CLEAN_MODEL, amount=productshot.CLEAN_COST_USD,
                               per_post=False)
                shot = conn.execute(
                    """INSERT INTO product_shots (handle, source_url, status, job, cost_usd)
                       VALUES (%s, %s, 'pending', '{}'::jsonb, %s) RETURNING *""",
                    (handle, source, productshot.CLEAN_COST_USD)).fetchone()
        except BudgetExceeded as exc:
            release(ctx, a["id"], None, str(exc))
            return {"status": "budget_blocked"}
    return _advance_shot(ctx, a, shot, swap)


def _unusable(ctx: Ctx, a: dict, reason: str, swap: bool) -> dict:
    return _swap_product(ctx, a, reason) if swap else {"status": "unusable", "reason": reason}


def _advance_shot(ctx: Ctx, a: dict, shot: dict, swap: bool = True) -> dict:
    """pending → clean (edit model) → matte (background removal) → check → ready | rejected."""
    handle, job = shot["handle"], dict(shot["job"] or {})
    try:
        if not job.get("phase"):
            sub = ctx.fal.submit(productshot.CLEAN_MODEL, productshot.clean_payload(shot["source_url"]))
            job = {"phase": "clean", "status_url": sub["status_url"], "response_url": sub["response_url"]}
            _save_shot_job(ctx, handle, job)
        if job["phase"] == "clean":
            if not _fal_done(ctx, job["status_url"]):
                return _shot_waiting(ctx, a, shot, swap)
            clean_url = ctx.fal.result(job["response_url"])["images"][0]["url"]
            sub = ctx.fal.submit(productshot.MATTE_MODEL, productshot.matte_payload(clean_url))
            job = {"phase": "matte", "clean_url": clean_url,
                   "status_url": sub["status_url"], "response_url": sub["response_url"]}
            _save_shot_job(ctx, handle, job)
        if not _fal_done(ctx, job["status_url"]):
            return _shot_waiting(ctx, a, shot, swap)
        matte = ctx.fal.download(ctx.fal.result(job["response_url"])["images"][0]["url"])
        source = ctx.fal.download(shot["source_url"])
    except GenerationError as exc:
        if exc.retryable:
            _provider_alert(ctx, exc)
            release(ctx, a["id"], None, f"product shot: {exc}")
            return {"status": "provider_retry"}
        return _fail_shot(ctx, a, handle, "failed", f"provider: {exc}", swap)
    try:
        cutout = productshot.crop_to_alpha(matte)
    except productshot.CutoutError as exc:
        return _fail_shot(ctx, a, handle, "rejected", str(exc), swap)
    product = _as_product(a["product"])
    try:
        check = ctx.llm.run("shot_check", ShotCheck, (
            f"Product: {product.title} ({product.eyebrow.lower()}).\nFirst image: the original store photo. "
            "Second image: the cleaned cut-out. Is the cut-out the photographed product, and clean enough for "
            "a TSE ad?"),
            images=[Image(productshot.as_png(source), "image/png"), Image(productshot.on_grey(cutout), "image/png")],
            ref=f"shot:{handle}")
    except (LLMError, BudgetExceeded) as exc:
        release(ctx, a["id"], None, f"product shot check: {exc}")
        return {"status": "error", "error": str(exc)}
    usable = (check.verdict == "use" and check.is_cartridge and check.looks_real and check.is_the_photographed_product
              and check.shows_the_right_quantity
              and not check.packaging_visible and not check.text_or_logo_visible and not check.damaged_or_dirty)
    key, _ = ctx.storage.put(f"products/{handle}", cutout, "png")
    ctx.db.execute(
        """UPDATE product_shots SET status = %s, asset = %s, reason = %s, job = job || %s, updated_at = now()
           WHERE handle = %s""",
        ("ready" if usable else "rejected", key, "; ".join(check.issues)[:500] or None,
         Jsonb({"check": check.model_dump()}), handle))
    if not usable:
        ctx.log("shots", "warn", f"product photo for {handle} rejected: {'; '.join(check.issues)[:200]}",
                {"handle": handle, "asset": key})
        return _unusable(ctx, a, "; ".join(check.issues) or "photo check failed", swap)
    ctx.log("shots", "info", f"product shot ready for {handle}", {"handle": handle, "asset": key})
    release(ctx, a["id"])
    return {"status": "shot_ready", "handle": handle, "asset": key}


def _provider_alert(ctx: Ctx, exc: Exception) -> None:
    """An empty or locked fal account stops every image: say so once a day."""
    if not is_account_blocked(exc):
        return
    if not ctx.db.one("""SELECT 1 AS x FROM events WHERE level = 'alert' AND message LIKE 'fal account blocked%%'
                         AND created_at > now() - interval '24 hours'"""):
        ctx.log("produce", "alert", f"fal account blocked (top up the balance); images paused: {str(exc)[:160]}",
                {"urgent": True})


def _fal_done(ctx: Ctx, status_url: str) -> bool:
    deadline = time.monotonic() + ctx.poll_seconds
    while True:
        if ctx.fal.status(status_url) == "COMPLETED":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(ctx.poll_interval)


def _save_shot_job(ctx: Ctx, handle: str, job: dict) -> None:
    ctx.db.execute("UPDATE product_shots SET job = %s, updated_at = now() WHERE handle = %s", (Jsonb(job), handle))


def _shot_waiting(ctx: Ctx, a: dict, shot: dict, swap: bool = True) -> dict:
    aged = ctx.db.one("SELECT now() - created_at > %s AS old FROM product_shots WHERE handle = %s",
                      (JOB_TIMEOUT, shot["handle"]))["old"]
    if aged:
        return _fail_shot(ctx, a, shot["handle"], "failed", "timed out", swap)
    release(ctx, a["id"])
    return {"status": "waiting"}


def _fail_shot(ctx: Ctx, a: dict, handle: str, status: str, reason: str, swap: bool = True) -> dict:
    with ctx.db.tx() as conn:
        row = conn.execute("""UPDATE product_shots SET status = %s, reason = %s, updated_at = now()
                              WHERE handle = %s RETURNING job""", (status, reason[:500], handle)).fetchone()
        if status == "failed" and (row["job"] or {}).get("phase") in (None, "clean"):
            # fal bills nothing for a request that never produced an image.
            release_visual(conn, assignment_id=a["id"], job_ref=f"shot:{handle}", provider="fal",
                           model=productshot.CLEAN_MODEL, amount=productshot.CLEAN_COST_USD, reason=reason[:200])
            conn.execute("UPDATE product_shots SET cost_usd = 0 WHERE handle = %s", (handle,))
    ctx.log("shots", "warn", f"product shot for {handle} {status}: {reason[:200]}", {"handle": handle})
    return _unusable(ctx, a, reason, swap)


def _swap_product(ctx: Ctx, a: dict, reason: str) -> dict:
    """Give a spotlight whose product has no usable photo another product.
    Only `new` assignments get here, so no copy has been written yet."""
    old = a["product"]["handle"]
    rng = random.Random(f"swap:{a['id']}:{old}")
    picks = _pick_products(ctx, 1, rng, ctx.now()) if ctx.catalogue is not None else []
    if not picks:
        ctx.log("shots", "alert", f"assignment {a['id']}: no product with a clean photo left ({reason[:120]})",
                {"assignment_id": a["id"]})
        release(ctx, a["id"], "failed", f"no product with a clean photo: {reason[:200]}")
        return {"status": "failed", "assignment_id": a["id"]}
    p = picks[0]
    camp = ctx.db.one("SELECT proposition FROM campaigns WHERE id = %s", (a["campaign_id"],))
    angle = (f"Who buys the {p.display_title} and why now; show it as proof of this week's "
             f"proposition: {camp['proposition']}")
    ctx.db.execute("UPDATE assignments SET product = %s, angle = %s, updated_at = now() WHERE id = %s",
                   (Jsonb({**p.as_dict(), "fetched_at": ctx.now().isoformat()}), angle, a["id"]))
    release(ctx, a["id"], None, f"swapped {old}: {reason[:200]}")
    ctx.log("shots", "info", f"assignment {a['id']}: {old} has no clean photo; spotlighting {p.handle} instead",
            {"assignment_id": a["id"], "from": old, "to": p.handle, "reason": reason[:200]})
    return {"status": "product_swapped", "assignment_id": a["id"], "from": old, "to": p.handle}


# =============================================================================
# Creative development: copywriter → creative director → copy QC
# =============================================================================

def develop(ctx: Ctx) -> dict:
    settings = ctx.db.settings()
    # A topical post waits until its story can be chosen fresh.
    # A spotlight is developed only once its product photo is ready (see prepare_shots).
    a = claim(ctx, ("new", "developing"), "AND (topical IS NULL OR topical <> '{}'::jsonb OR slot_at <= %s) "
              "AND (product IS NULL OR EXISTS (SELECT 1 FROM product_shots s "
              "WHERE s.handle = assignments.product->>'handle' AND s.status = 'ready'))",
              (ctx.now() + timedelta(hours=int(settings["topical_lead_hours"])),))
    if not a:
        return {"status": "idle"}
    try:
        if a.get("topical") == {}:
            a["topical"] = research_topical(ctx, a)
        if a["attempts"] >= settings["max_concept_rounds"]:
            ctx.log("develop", "alert", f"assignment {a['id']} exhausted {a['attempts']} concept rounds",
                    {"assignment_id": a["id"]})
            release(ctx, a["id"], "failed", "concept rounds exhausted")
            return {"status": "failed", "assignment_id": a["id"]}
        result = _develop_round(ctx, a, settings)
        return result
    except (LLMError, BudgetExceeded) as exc:
        ctx.log("develop", "error", f"assignment {a['id']}: {exc}", {"assignment_id": a["id"]})
        release(ctx, a["id"], "developing", str(exc))
        return {"status": "error", "assignment_id": a["id"], "error": str(exc)}
    except Exception as exc:
        release(ctx, a["id"], None, f"unexpected: {exc}")
        raise


def _assignment_context(ctx: Ctx, a: dict) -> str:
    camp = ctx.db.one("SELECT * FROM campaigns WHERE id = %s", (a["campaign_id"],))
    avoid = camp["brief"].get("territories_to_avoid", [])
    return (
        f"## Campaign\n{camp['name']}\nProposition: {camp['proposition']}\nInsight: {camp['insight']}\n"
        f"Territories to avoid: {', '.join(avoid) or 'none'}\n\n"
        f"## Assignment\nPillar: {a['pillar']}\nAngle: {a['angle']}\nAudience: {a['audience']}\n"
        f"Publishes: {a['slot_at'].astimezone(SAST):%A %d %B, %H:%M} SAST\n"
        + (_product_context(a["product"]) if a.get("product") else "")
        + (_topical_context(a["topical"]) if (a.get("topical") or {}).get("story") else "")
    )


def _topical_context(t: dict) -> str:
    return (
        "\n## TOPICAL POST — a quiet wink at this week's news\n"
        f"Story everyone knows: {t['story']}\n"
        f"Hidden angle: {t['angle']}\n"
        + (f"Stay away from: {', '.join(t['avoid'])}\n" if t.get("avoid") else "")
        + "The ad must still make complete sense to someone who missed the story. Never name people, teams, "
        "brands, events or sponsors, or use their slogans; allude through the situation. No claims about the "
        "story, no link between TSE and it, no mocking, no sides.\n"
    )


def _product_context(p: dict) -> str:
    product = _as_product(p)
    return (
        "\n## PRODUCT SPOTLIGHT — this ad sells one real product\n"
        f"Product: {product.display_title} (SKU {product.sku}), {product.eyebrow.lower()}, brand {product.brand}.\n"
        f"Price today: {product.price_label} incl. VAT. Page: /products/{product.handle}\n"
        "The renderer sets the product name, the line "
        f"'{product.eyebrow}' and the price large in the image, from live store data. You write:\n"
        f"- `headline`: exactly '{product.headline}' (it is replaced by the store title anyway)\n"
        "- `support_line`: one short line (≤ 10 words) giving the reason to buy — the idea of the ad\n"
        "- captions that name the product and send people to the product page. NEVER write the price "
        "or any rand amount in the captions or support line: the price lives only in the image so it "
        "can be updated if the store changes it. Don't list compatible printer models — they are not in "
        "your brief; say the page shows which printers it fits.\n"
        "- `visual`: a product-free still life that suits this product (no cartridges, no boxes, no "
        "printers with logos) — the type is the hero.\n"
    )


def _as_product(p: dict) -> Product:
    return Product(**{k: p[k] for k in ("handle", "title", "sku", "brand", "cartridge_type", "compatible", "price_zar")})


def _develop_round(ctx: Ctx, a: dict, settings: dict) -> dict:
    round_no = a["attempts"] + 1
    direction = ""
    if a["attempts"] > 0:
        prior = ctx.db.query(
            "SELECT headline, rejection FROM concepts WHERE assignment_id = %s AND status = 'rejected' ORDER BY id DESC LIMIT 6",
            (a["id"],))
        last_review = ctx.db.one(
            "SELECT review FROM concepts WHERE assignment_id = %s AND review IS NOT NULL ORDER BY id DESC LIMIT 1", (a["id"],))
        direction = "\n## Previous round was sent back\n" + "\n".join(
            f"- {p['headline']!r}: {p['rejection']}" for p in prior)
        if last_review and last_review["review"].get("revision_direction"):
            direction += f"\nCreative director's direction: {last_review['review']['revision_direction']}"

    mem = memory.brief_for_writers(ctx.db, exclude_assignment=a["id"])
    brief = _assignment_context(ctx, a)
    n_concepts = int(settings["concepts_per_round"])
    concepts = ctx.llm.run("copywriter", ConceptSet,
                           f"{brief}\n{mem}\n{direction}\n\nWrite {n_concepts} genuinely different concepts.",
                           ref=f"assignment:{a['id']}:copy:{round_no}").concepts
    if not concepts:
        raise LLMError("copywriter returned no concepts")

    ids = []
    with ctx.db.tx() as conn:
        for c in concepts:
            row = conn.execute(
                """INSERT INTO concepts (assignment_id, round, idea, insight, headline, support_line, visual,
                                         territory, claims, data, prompt_version)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (a["id"], round_no, c.idea, c.insight, c.headline.strip(), c.support_line.strip(), c.visual,
                 c.territory.strip().lower(), Jsonb(c.claims), Jsonb(c.model_dump()), PROMPT_VERSION),
            ).fetchone()
            ids.append(row["id"])

    listing = "\n\n".join(
        f"### Concept {i}\n{json.dumps(c.model_dump(), indent=1)}" for i, c in enumerate(concepts))
    review = ctx.llm.run("director", DirectorReview,
                         f"{brief}\n{mem}\n\n## Concepts to judge\n{listing}",
                         ref=f"assignment:{a['id']}:director:{round_no}")

    scores = {s.concept_index: s for s in review.scores}
    ranked = sorted(
        (i for i, s in scores.items()
         if s.verdict == "approve" and s.clarity >= MIN_CLARITY and 0 <= i < len(concepts)),
        key=lambda i: (i != review.selected_index, -_total(scores[i])),
    )
    history = memory.recent_work(ctx.db, days=120, exclude_assignment=a["id"])
    reassurance_uses = memory.recent_reassurance_uses(ctx.db, exclude_assignment=a["id"])
    stale = stale_facts(ctx.db)
    chosen = None
    with ctx.db.tx() as conn:
        for i, cid in enumerate(ids):
            s = scores.get(i)
            conn.execute("UPDATE concepts SET review = %s WHERE id = %s",
                         (Jsonb({**(s.model_dump() if s else {}), "revision_direction": review.revision_direction,
                                 "selection_reason": review.selection_reason}), cid))
        if review.selected_index >= 0:
            for i in ranked:
                c = concepts[i]
                headline = (review.headline_edit.strip() if i == review.selected_index and review.headline_edit.strip()
                            else c.headline.strip())
                if a.get("product"):
                    headline = _as_product(a["product"]).headline  # store data, never the model's wording
                qc = QCResult()
                check_copy({"headline": headline, "support_line": c.support_line, "claims": c.claims},
                           c.caption_facebook.replace("{link}", ""), c.caption_instagram, c.hashtags, qc, stale,
                           product=a.get("product"))
                check_reassurance("" if a.get("product") else headline, c.support_line,
                                  f"{c.caption_facebook} {c.caption_instagram}", c.claims, reassurance_uses, qc)
                if not a.get("product"):  # a product's own name is not a repeated idea
                    check_repetition(headline, "", history, qc)
                if qc.passed:
                    chosen = i
                    conn.execute("UPDATE concepts SET status = 'selected', headline = %s WHERE id = %s",
                                 (headline, ids[i]))
                    break
                conn.execute("UPDATE concepts SET status = 'rejected', rejection = %s WHERE id = %s",
                             ("copy QC: " + "; ".join(f.detail for f in qc.findings), ids[i]))
        for i, cid in enumerate(ids):
            if i == chosen:
                continue
            s = scores.get(i)
            conn.execute(
                "UPDATE concepts SET status = 'rejected', rejection = coalesce(rejection, %s) WHERE id = %s AND status = 'candidate'",
                (("director: " + s.notes) if s else "not reviewed", cid))

    if chosen is None:
        ctx.log("develop", "info", f"assignment {a['id']} round {round_no}: nothing approved",
                {"direction": review.revision_direction})
        release(ctx, a["id"], "developing", "no concept approved", attempts_inc=1)
        return {"status": "revising", "assignment_id": a["id"], "round": round_no}
    release(ctx, a["id"], "concept_ready", None, attempts_inc=1)
    ctx.log("develop", "info", f"assignment {a['id']}: selected {concepts[chosen].headline!r}",
            {"concept_id": ids[chosen]})
    return {"status": "concept_ready", "assignment_id": a["id"], "concept_id": ids[chosen],
            "headline": concepts[chosen].headline}


def _total(s) -> int:
    return (s.originality + s.insight + s.memorability + s.relevance + s.visual_potential
            + s.commercial_usefulness + s.craft + s.clarity)


# =============================================================================
# Production: art direction → generation (async) → render
# =============================================================================

def utm_link(ctx: Ctx, campaign_week: date, creative_id: int, platform: str = "facebook",
             product: dict | None = None) -> str:
    prefix = ctx.db.setting("utm_campaign_prefix")
    path = f"/products/{product['handle']}" if product else "/"
    return (f"{ctx.env.site_url}{path}?utm_source={platform}&utm_medium=social"
            f"&utm_campaign={prefix}-{campaign_week:%Y-%m-%d}&utm_content=c{creative_id}")


def produce(ctx: Ctx) -> dict:
    """Art-direct and submit generation for the next assignment that needs it."""
    a = claim(ctx, ("concept_ready", "in_production"),
              """AND NOT EXISTS (SELECT 1 FROM creatives c WHERE c.assignment_id = assignments.id
                                 AND c.status IN ('rendered', 'generating', 'generated'))""")
    if not a:
        return {"status": "idle"}
    try:
        return _produce(ctx, a)
    except Exception as exc:
        release(ctx, a["id"], None, f"unexpected: {exc}")
        raise


def collect(ctx: Ctx) -> dict:
    """Collect a finished generation job and render it."""
    a = claim(ctx, ("in_production",),
              """AND EXISTS (SELECT 1 FROM creatives c WHERE c.assignment_id = assignments.id
                             AND c.status IN ('generating', 'generated'))""")
    if not a:
        return {"status": "idle"}
    try:
        cr = ctx.db.one("""SELECT * FROM creatives WHERE assignment_id = %s AND status IN ('generating', 'generated')
                           ORDER BY attempt DESC LIMIT 1""", (a["id"],))
        if cr["status"] == "generating":
            outcome = _collect(ctx, a, cr)
            if outcome != "generated":
                release(ctx, a["id"], "in_production", None if outcome == "waiting" else outcome)
                return {"status": outcome, "creative_id": cr["id"]}
            cr = ctx.db.one("SELECT * FROM creatives WHERE id = %s", (cr["id"],))
        if a.get("product") and not _composited(cr):
            outcome = _composite(ctx, a, cr)
            if outcome != "composited":
                release(ctx, a["id"], "in_production", None if outcome == "waiting" else outcome)
                return {"status": outcome, "creative_id": cr["id"]}
            cr = ctx.db.one("SELECT * FROM creatives WHERE id = %s", (cr["id"],))
        return _render(ctx, a, cr)
    except Exception as exc:
        release(ctx, a["id"], None, f"unexpected: {exc}")
        raise


def _active_creative(ctx: Ctx, assignment_id: int) -> dict | None:
    return ctx.db.one(
        """SELECT * FROM creatives WHERE assignment_id = %s AND status IN ('art_directed', 'budget_blocked')
           ORDER BY attempt DESC LIMIT 1""", (assignment_id,))


def _produce(ctx: Ctx, a: dict) -> dict:
    settings = ctx.db.settings()
    cr = _active_creative(ctx, a["id"])
    if cr is None:
        attempts = ctx.db.one("SELECT coalesce(max(attempt), 0) AS n FROM creatives WHERE assignment_id = %s", (a["id"],))["n"]
        # The cap counts images of the selected concept only, so a re-developed ad starts fresh (#559).
        tries = ctx.db.one(
            """SELECT count(*) AS n FROM creatives WHERE concept_id = (
                   SELECT id FROM concepts WHERE assignment_id = %s AND status = 'selected' ORDER BY id DESC LIMIT 1)""",
            (a["id"],))["n"]
        if tries >= settings["max_production_attempts"]:
            ctx.log("produce", "alert", f"assignment {a['id']} exhausted {tries} production attempts",
                    {"assignment_id": a["id"]})
            release(ctx, a["id"], "failed", "production attempts exhausted")
            return {"status": "failed", "assignment_id": a["id"]}
        try:
            cr = _art_direct(ctx, a, attempts + 1)
        except LLMError as exc:
            release(ctx, a["id"], "concept_ready", str(exc))
            return {"status": "error", "error": str(exc)}
    outcome = _submit(ctx, a, cr, settings)
    if outcome == "post_budget_spent":
        ctx.log("produce", "alert", f"assignment {a['id']} spent its per-ad image budget without an approved ad",
                {"assignment_id": a["id"]})
        release(ctx, a["id"], "failed", "per-ad image budget spent")
        return {"status": "failed", "assignment_id": a["id"]}
    release(ctx, a["id"], "in_production", None if outcome == "submitted" else outcome)
    return {"status": outcome, "creative_id": cr["id"]}


def _art_direct(ctx: Ctx, a: dict, attempt: int) -> dict:
    concept = ctx.db.one("SELECT * FROM concepts WHERE assignment_id = %s AND status = 'selected' ORDER BY id DESC LIMIT 1",
                         (a["id"],))
    if not concept:
        raise LLMError("no selected concept")
    feedback = ""
    prior = ctx.db.query(
        """SELECT cr.attempt, cr.image_prompt, q.findings FROM creatives cr
           JOIN qc_reviews q ON q.creative_id = cr.id AND NOT q.passed
           WHERE cr.assignment_id = %s ORDER BY cr.attempt""", (a["id"],))
    if prior:
        feedback = "\n## Earlier attempts were rejected by QC — fix these\n" + "\n".join(
            f"- attempt {p['attempt']}: {json.dumps(p['findings'])[:800]}" for p in prior)
    history = memory.recent_work(ctx.db, days=60, exclude_assignment=a["id"])[:15]
    recent_prompts = "\n".join(f"- {h['image_prompt'][:200]}" for h in history if h.get("image_prompt"))
    models = "\n".join(f"- {k}: {v['label']} (≈${v['est_cost_usd']}/image)" for k, v in IMAGE_MODELS.items())
    data = concept["data"]
    brief = ctx.llm.run("art_director", ArtBrief, (
        f"{_assignment_context(ctx, a)}\n## Approved concept\nHeadline: {concept['headline']}\n"
        f"Support line: {concept['support_line']}\nIdea: {concept['idea']}\nVisual: {concept['visual']}\n\n"
        f"## Available image models\n{models}\n\n## Recent image prompts — do not repeat these compositions\n"
        f"{recent_prompts or '- none yet'}\n{feedback}"), ref=f"assignment:{a['id']}:art:{attempt}")
    if brief.model not in IMAGE_MODELS:
        brief.model = ctx.db.setting("image_model")
    if a.get("product"):
        brief.layout = "spotlight"  # the product name and price are the hero
        brief.text_zone = "top"  # the real product stands on the surface in the bottom third
    prompt = brief.prompt.strip()
    if a.get("product"):
        prompt += (" The bottom third of the frame is a clear, level, empty surface in soft side light,"
                   " with nothing standing on it in the middle.")
        if "no cartridges" not in prompt.lower():
            prompt += " No cartridges, toner, ink bottles, packaging, boxes or printers in the frame."
    if "no text" not in prompt.lower():
        prompt += " No text, letters, numbers, labels, logos or watermarks anywhere in the image."
    hashtags = " ".join(h if h.startswith("#") else f"#{h}" for h in data.get("hashtags", [])[:2])
    with ctx.db.tx() as conn:
        camp_week = conn.execute("SELECT week_start FROM campaigns WHERE id = %s", (a["campaign_id"],)).fetchone()["week_start"]
        row = conn.execute(
            """INSERT INTO creatives (assignment_id, concept_id, attempt, art_brief, image_prompt, model, layout,
                                      caption_facebook, caption_instagram)
               VALUES (%s, %s, %s, %s, %s, %s, %s, '', '') RETURNING id""",
            (a["id"], concept["id"], attempt, Jsonb(brief.model_dump()), prompt, brief.model, brief.layout),
        ).fetchone()
        link = utm_link(ctx, camp_week, row["id"], product=a.get("product"))
        fb = data["caption_facebook"]
        fb = fb.replace("{link}", link) if "{link}" in fb else f"{fb.rstrip()}\n\n{link}"
        ig = data["caption_instagram"].rstrip() + (f"\n\n{hashtags}" if hashtags else "")
        conn.execute("UPDATE creatives SET caption_facebook = %s, caption_instagram = %s, link_url = %s WHERE id = %s",
                     (fb, ig, link, row["id"]))
        conn.execute("UPDATE assignments SET status = 'in_production' WHERE id = %s", (a["id"],))
        return conn.execute("SELECT * FROM creatives WHERE id = %s", (row["id"],)).fetchone()


def _submit(ctx: Ctx, a: dict, cr: dict, settings: dict) -> str:
    model = cr["model"]
    spec = IMAGE_MODELS[model]
    est = float(spec["est_cost_usd"])
    payload = spec["input"](cr["image_prompt"], None)  # type: ignore[operator]
    job = ctx.db.one("SELECT * FROM generation_jobs WHERE creative_id = %s AND status = 'reserved' ORDER BY id DESC LIMIT 1",
                     (cr["id"],))
    if job is None and ctx.fal is None:
        # Reserve nothing until there is a provider to spend it on.
        ctx.log("produce", "error", "FAL_KEY not configured; cannot generate", {"creative_id": cr["id"]})
        return "no_provider"
    if job is None:
        try:
            with ctx.db.tx() as conn:
                job = conn.execute(
                    """INSERT INTO generation_jobs (creative_id, provider, model, est_cost_usd, input)
                       VALUES (%s, 'fal', %s, %s, %s) RETURNING *""",
                    (cr["id"], model, est, Jsonb(payload))).fetchone()
                reserve_visual(conn, settings=settings, assignment_id=a["id"], job_ref=f"job:{job['id']}",
                               provider="fal", model=model, amount=est, concept_id=cr["concept_id"])
        except BudgetExceeded as exc:
            if exc.scope == "post":
                # This ad has spent its image allowance: more ticks can't change that.
                ctx.db.execute("UPDATE creatives SET status = 'failed', last_error = %s, updated_at = now() WHERE id = %s",
                               (str(exc), cr["id"]))
                return "post_budget_spent"
            ctx.db.execute("UPDATE creatives SET status = 'budget_blocked', last_error = %s, updated_at = now() WHERE id = %s",
                           (str(exc), cr["id"]))
            # Retried every tick until the month turns: say so once a day, not every tick.
            if not ctx.db.one("""SELECT 1 AS x FROM events WHERE level = 'alert' AND message LIKE 'monthly visual budget%%'
                                 AND created_at > now() - interval '24 hours'"""):
                ctx.log("produce", "alert", f"monthly visual budget: {exc}; image generation paused until next month")
            return "budget_blocked"
    if ctx.fal is None:
        ctx.log("produce", "error", "FAL_KEY not configured; cannot generate", {"creative_id": cr["id"]})
        return "no_provider"
    try:
        sub = ctx.fal.submit(model, payload)
    except GenerationError as exc:
        if exc.retryable:
            _provider_alert(ctx, exc)
            ctx.log("produce", "warn", f"fal submit retryable failure: {exc}", {"job_id": job["id"]})
            return "provider_retry"
        with ctx.db.tx() as conn:
            conn.execute("UPDATE generation_jobs SET status = 'failed', error = %s, completed_at = now() WHERE id = %s",
                         (str(exc), job["id"]))
            release_visual(conn, assignment_id=a["id"], job_ref=f"job:{job['id']}", provider="fal", model=model,
                           amount=est, reason="submit rejected")
            conn.execute("UPDATE creatives SET status = 'failed', last_error = %s WHERE id = %s", (str(exc), cr["id"]))
        ctx.log("produce", "error", f"fal rejected job {job['id']}: {exc}", {"creative_id": cr["id"]})
        return "generation_failed"
    with ctx.db.tx() as conn:
        conn.execute(
            "UPDATE generation_jobs SET status = 'submitted', request_id = %s, output = %s WHERE id = %s",
            (sub["request_id"], Jsonb({"status_url": sub["status_url"], "response_url": sub["response_url"]}), job["id"]))
        conn.execute("UPDATE creatives SET status = 'generating', last_error = NULL, updated_at = now() WHERE id = %s",
                     (cr["id"],))
    return "submitted"


def _collect(ctx: Ctx, a: dict, cr: dict) -> str:
    job = ctx.db.one("SELECT * FROM generation_jobs WHERE creative_id = %s AND status = 'submitted' ORDER BY id DESC LIMIT 1",
                     (cr["id"],))
    if job is None:
        ctx.db.execute("UPDATE creatives SET status = 'art_directed' WHERE id = %s", (cr["id"],))
        return "resubmit"
    if ctx.fal is None:
        return "no_provider"
    urls = job["output"]
    deadline = time.monotonic() + ctx.poll_seconds
    status = "UNKNOWN"
    try:
        while True:
            status = ctx.fal.status(urls["status_url"])
            if status == "COMPLETED" or time.monotonic() >= deadline:
                break
            time.sleep(ctx.poll_interval)
    except GenerationError as exc:
        if not exc.retryable:
            return _fail_job(ctx, a, cr, job, str(exc))
        return "waiting"
    if status != "COMPLETED":
        # Provider timeouts are wall-clock, measured by the database.
        aged = ctx.db.one("SELECT now() - created_at > %s AS old FROM generation_jobs WHERE id = %s",
                          (JOB_TIMEOUT, job["id"]))["old"]
        if aged:
            return _fail_job(ctx, a, cr, job, f"timed out in state {status}")
        return "waiting"
    try:
        result = ctx.fal.result(urls["response_url"])
        image = ctx.fal.download(result["images"][0]["url"])
    except GenerationError as exc:
        if exc.retryable:
            return "waiting"
        return _fail_job(ctx, a, cr, job, str(exc))
    key, _ = ctx.storage.put(f"plates/a{a['id']}-c{cr['id']}", image, "png")
    with ctx.db.tx() as conn:
        conn.execute("UPDATE generation_jobs SET status = 'completed', completed_at = now(), output = output || %s WHERE id = %s",
                     (Jsonb({"result": result}), job["id"]))
        conn.execute("UPDATE creatives SET status = 'generated', raw_asset = %s, updated_at = now() WHERE id = %s",
                     (key, cr["id"]))
    return "generated"


def _fail_job(ctx: Ctx, a: dict, cr: dict, job: dict, error: str) -> str:
    with ctx.db.tx() as conn:
        conn.execute("UPDATE generation_jobs SET status = 'failed', error = %s, completed_at = now() WHERE id = %s",
                     (error, job["id"]))
        # fal does not bill failed requests; give the reservation back.
        release_visual(conn, assignment_id=a["id"], job_ref=f"job:{job['id']}", provider="fal", model=job["model"],
                       amount=float(job["est_cost_usd"]), reason=error[:200])
        conn.execute("UPDATE creatives SET status = 'failed', last_error = %s WHERE id = %s", (error, cr["id"]))
    ctx.log("produce", "error", f"generation job {job['id']} failed: {error}", {"creative_id": cr["id"]})
    return "generation_failed"


def render_creative(plate: bytes, a: dict, concept: dict, brief: dict, preferred: str,
                    product_image: bytes | None = None):
    """Render one creative. Spotlights take name and price from the assignment's
    store data and show the real product; other ads fall back to safer layouts
    if the type won't fit."""
    common = dict(support_line=concept["support_line"] or "", text_zone=brief.get("text_zone", "bottom"),
                  tone=brief.get("tone", "dark"), accent=brief.get("accent", "none"))
    if a.get("product"):
        p = _as_product(a["product"])
        if (brief.get("composite") or {}).get("done"):
            product_image = None  # already in the photograph
        return render(plate, layout="spotlight", headline=p.headline, eyebrow=p.eyebrow, price=p.price_label,
                      product_image=product_image, **common)
    last: RenderError | None = None
    for layout in [preferred] + [x for x in ("editorial", "poster") if x != preferred]:
        try:
            return render(plate, layout=layout, headline=concept["headline"], **common)
        except RenderError as exc:
            last = exc
    raise last  # type: ignore[misc]


def _composited(cr: dict) -> bool:
    return bool((cr["art_brief"].get("composite") or {}).get("done"))


def _composite(ctx: Ctx, a: dict, cr: dict) -> str:
    """Have the image model put the real product into the plate: it matches
    perspective, light and contact far better than pasting a flat cut-out.
    The composited photograph becomes the creative's raw asset; the original
    plate is kept in art_brief.composite.plate."""
    handle = a["product"]["handle"]
    cutout = product_image(ctx, handle)
    if cutout is None:
        return "no_product_shot"
    job = dict(cr["art_brief"].get("composite") or {})
    ref = f"composite:{cr['id']}"
    try:
        if not job.get("status_url"):
            if ctx.fal is None:
                return "no_provider"
            try:
                with ctx.db.tx() as conn:
                    reserve_visual(conn, settings=ctx.db.settings(), assignment_id=a["id"], job_ref=ref,
                                   provider="fal", model=productshot.CLEAN_MODEL,
                                   amount=productshot.COMPOSITE_COST_USD, per_post=False)
            except BudgetExceeded as exc:
                ctx.log("produce", "warn", f"composite for creative {cr['id']} blocked: {exc}")
                return "budget_blocked"
            plate = ctx.storage.read(cr["raw_asset"])
            sub = ctx.fal.submit(productshot.CLEAN_MODEL,
                                 productshot.composite_payload(plate, cutout, cr["art_brief"].get("text_zone", "top")))
            job = {"status_url": sub["status_url"], "response_url": sub["response_url"], "plate": cr["raw_asset"]}
            ctx.db.execute("UPDATE creatives SET art_brief = art_brief || %s WHERE id = %s",
                           (Jsonb({"composite": job}), cr["id"]))
        if not _fal_done(ctx, job["status_url"]):
            return "waiting"
        image = ctx.fal.download(ctx.fal.result(job["response_url"])["images"][0]["url"])
    except GenerationError as exc:
        if exc.retryable:
            _provider_alert(ctx, exc)
            return "provider_retry"
        with ctx.db.tx() as conn:
            release_visual(conn, assignment_id=a["id"], job_ref=ref, provider="fal", model=productshot.CLEAN_MODEL,
                           amount=productshot.COMPOSITE_COST_USD, reason=str(exc)[:200])
            conn.execute("UPDATE creatives SET status = 'failed', last_error = %s WHERE id = %s",
                         (f"composite: {exc}"[:500], cr["id"]))
        ctx.log("produce", "error", f"composite for creative {cr['id']} failed: {exc}")
        return "generation_failed"
    key, _ = ctx.storage.put(f"plates/a{a['id']}-c{cr['id']}-product", image, "png")
    ctx.db.execute("UPDATE creatives SET raw_asset = %s, art_brief = art_brief || %s WHERE id = %s",
                   (key, Jsonb({"composite": {**job, "done": True, "asset": key}}), cr["id"]))
    ctx.log("produce", "info", f"creative {cr['id']}: product placed into the photograph ({handle})")
    return "composited"


def product_image(ctx: Ctx, handle: str) -> bytes | None:
    """The product's clean cut-out, or None if it has none (yet)."""
    shot = ctx.db.one("SELECT asset FROM product_shots WHERE handle = %s AND status = 'ready'", (handle,))
    return ctx.storage.read(shot["asset"]) if shot else None


def retrofit_spotlights(ctx: Ctx) -> list[dict]:
    """Put the real product into spotlights made before product shots existed,
    keeping their plate, layout and copy: prepare the product's shot, re-render
    with it, and send the new image through vision QC again. An ad whose
    product photo is unusable, or that fails QC with the product in it, is
    remade from scratch. A reviewer's approval of the old image is withdrawn."""
    out = []
    rows = ctx.db.query(
        """SELECT c.*, a.slot_at FROM creatives c JOIN assignments a ON a.id = c.assignment_id
           WHERE a.product IS NOT NULL AND a.slot_at > %s AND a.status IN ('produced', 'approved')
             AND c.status IN ('rendered', 'approved') AND c.final_asset IS NOT NULL
             AND coalesce(c.art_brief->'composite'->>'done', 'false') <> 'true'
           ORDER BY a.slot_at""", (ctx.now(),))
    for cr in rows:
        a = ctx.db.one("SELECT * FROM assignments WHERE id = %s", (cr["assignment_id"],))
        shot = _prepare_shot(ctx, a, swap=False)
        if shot["status"] == "unusable":
            out.append({**_remake(ctx, a, cr, f"product photo unusable: {shot['reason'][:150]}"),
                        "slot_at": str(a["slot_at"])})
            continue
        if shot["status"] != "shot_ready":
            out.append({"creative_id": cr["id"], "slot_at": str(a["slot_at"]), "status": shot["status"],
                        "note": "product shot not ready yet; run again"})
            continue
        if not _composited(cr):
            outcome = _composite(ctx, a, cr)
            if outcome == "generation_failed":
                out.append({**_remake(ctx, a, cr, "the product could not be placed into the photo"),
                            "slot_at": str(a["slot_at"])})
                continue
            if outcome != "composited":
                out.append({"creative_id": cr["id"], "slot_at": str(a["slot_at"]), "status": outcome,
                            "note": "product not placed yet; run again"})
                continue
            cr = ctx.db.one("SELECT c.*, %s AS slot_at FROM creatives c WHERE id = %s", (a["slot_at"], cr["id"]))
        concept = ctx.db.one("SELECT * FROM concepts WHERE id = %s", (cr["concept_id"],))
        try:
            r = render_creative(ctx.storage.read(cr["raw_asset"]), a, concept, cr["art_brief"], cr["layout"])
        except RenderError as exc:
            out.append({**_remake(ctx, a, cr, f"no room for the product: {exc}"), "slot_at": str(a["slot_at"])})
            continue
        qc = QCResult()
        check_asset(r.jpeg, None, r.meta(), qc)
        try:
            passed, vision = vision_review(ctx, a, {**cr, "final_asset": None}, concept, r.jpeg, ctx.db.settings())
        except LLMError as exc:
            out.append({"creative_id": cr["id"], "slot_at": str(a["slot_at"]), "status": "error", "error": str(exc)})
            continue
        if not (qc.passed and passed):
            why = vision.summary if not passed else str([f.detail for f in qc.findings])
            out.append({**_remake(ctx, a, cr, f"failed QC with the product in it: {why[:200]}"),
                        "slot_at": str(a["slot_at"])})
            continue
        key, digest = ctx.storage.put(f"final/a{a['id']}-c{cr['id']}", r.jpeg, "jpg")
        ctx.db.execute(
            """UPDATE creatives SET final_asset = %s, final_sha256 = %s, art_brief = art_brief || %s,
                   human_approval = NULL, updated_at = now() WHERE id = %s""",
            (key, digest, Jsonb({"render": r.meta()}), cr["id"]))
        ctx.log("produce", "info", f"creative {cr['id']}: real product added ({a['product']['handle']})",
                {"asset": key, "vision": vision.score})
        out.append({"creative_id": cr["id"], "slot_at": str(a["slot_at"]), "status": "product_added",
                    "product": a["product"]["handle"], "vision": vision.score, "asset": ctx.storage.url(key)})
    return out


def _remake(ctx: Ctx, a: dict, cr: dict, reason: str) -> dict:
    """Retire this ad and send its slot back to the start (shot, copy, image)."""
    with ctx.db.tx() as conn:
        conn.execute("UPDATE creatives SET status = 'rejected', last_error = %s WHERE id = %s", (reason, cr["id"]))
        conn.execute("UPDATE concepts SET status = 'rejected', rejection = %s WHERE assignment_id = %s "
                     "AND status <> 'rejected'", (reason, a["id"]))
        conn.execute("UPDATE schedule SET creative_id = NULL, status = 'open', updated_at = now() "
                     "WHERE creative_id = %s AND status = 'filled'", (cr["id"],))
        conn.execute("UPDATE assignments SET status = 'new', attempts = 0, last_error = %s, locked_by = NULL, "
                     "locked_at = NULL, updated_at = now() WHERE id = %s", (reason, a["id"]))
    ctx.log("produce", "warn", f"creative {cr['id']} will be remade: {reason}", {"assignment_id": a["id"]})
    return {"creative_id": cr["id"], "status": "remade", "reason": reason}


def _render(ctx: Ctx, a: dict, cr: dict) -> dict:
    concept = ctx.db.one("SELECT * FROM concepts WHERE id = %s", (cr["concept_id"],))
    brief = cr["art_brief"]
    plate = ctx.storage.read(cr["raw_asset"])
    product_img = None
    if a.get("product"):
        product_img = product_image(ctx, a["product"]["handle"])
        if product_img is None or not _composited(cr):
            # Made before product shots existed: start again so it gets one.
            ctx.db.execute("UPDATE creatives SET status = 'rejected', last_error = %s WHERE id = %s",
                           ("no product shot", cr["id"]))
            ctx.db.execute("UPDATE concepts SET status = 'rejected', rejection = %s WHERE assignment_id = %s "
                           "AND status <> 'rejected'", ("remade with the real product", a["id"]))
            release(ctx, a["id"], "new", "waiting for a product shot")
            return {"status": "render_failed", "creative_id": cr["id"], "error": "no product shot"}
    try:
        r = render_creative(plate, a, concept, brief, cr["layout"], product_img)
    except RenderError as exc:
        last_error = str(exc)
        ctx.db.execute("UPDATE creatives SET status = 'rejected', last_error = %s WHERE id = %s", (last_error, cr["id"]))
        ctx.db.execute("UPDATE concepts SET status = 'rejected', rejection = %s WHERE id = %s",
                       (f"render: {last_error}", concept["id"]))
        release(ctx, a["id"], "developing", last_error)
        return {"status": "render_failed", "creative_id": cr["id"], "error": last_error}
    key, digest = ctx.storage.put(f"final/a{a['id']}-c{cr['id']}", r.jpeg, "jpg")
    ctx.db.execute(
        """UPDATE creatives SET status = 'rendered', final_asset = %s, final_sha256 = %s, width = %s, height = %s,
               layout = %s, art_brief = art_brief || %s, updated_at = now() WHERE id = %s""",
        (key, digest, r.width, r.height, r.layout, Jsonb({"render": r.meta()}), cr["id"]))
    release(ctx, a["id"], "produced")
    ctx.log("produce", "info", f"creative {cr['id']} rendered ({r.layout})", {"asset": key})
    return {"status": "rendered", "creative_id": cr["id"], "asset": key}


# =============================================================================
# Quality control
# =============================================================================

def quality_control(ctx: Ctx) -> dict:
    a = claim(ctx, ("produced",))
    if not a:
        return {"status": "idle"}
    try:
        return _qc(ctx, a)
    except Exception as exc:
        release(ctx, a["id"], None, f"unexpected: {exc}")
        raise


def _qc(ctx: Ctx, a: dict) -> dict:
    settings = ctx.db.settings()
    cr = ctx.db.one("SELECT * FROM creatives WHERE assignment_id = %s AND status = 'rendered' ORDER BY attempt DESC LIMIT 1",
                    (a["id"],))
    if not cr:
        release(ctx, a["id"], "concept_ready", "no rendered creative")
        return {"status": "noop"}
    concept = ctx.db.one("SELECT * FROM concepts WHERE id = %s", (cr["concept_id"],))
    jpeg = ctx.storage.read(cr["final_asset"])

    det = QCResult()
    check_copy({"headline": concept["headline"], "support_line": concept["support_line"], "claims": concept["claims"]},
               cr["caption_facebook"].replace(cr["link_url"] or "", ""), cr["caption_instagram"],
               concept["data"].get("hashtags", []), det, stale_facts(ctx.db), product=a.get("product"))
    # A product's name is not a repeated idea ("Brother TN 277." vs "TN 279."); compositions still are.
    check_repetition("" if a.get("product") else concept["headline"], cr["image_prompt"],
                     memory.recent_work(ctx.db, days=120, exclude_assignment=a["id"]), det)
    check_asset(jpeg, cr["final_sha256"], cr["art_brief"].get("render", {}), det)
    ctx.db.execute("INSERT INTO qc_reviews (creative_id, kind, passed, findings) VALUES (%s, 'deterministic', %s, %s)",
                   (cr["id"], det.passed, Jsonb([f.as_dict() for f in det.findings])))
    if not det.passed:
        return _qc_reject(ctx, a, cr, concept, det.targets, [f.detail for f in det.findings])

    try:
        passed, vision = vision_review(ctx, a, cr, concept, jpeg, settings)
    except LLMError as exc:
        release(ctx, a["id"], "produced", f"vision QC unavailable: {exc}")
        return {"status": "error", "error": str(exc)}
    if not passed:
        target = {"copy"} if vision.verdict == "reject" else {"image"}
        if any(i.category == "claim" for i in vision.issues):
            target = {"copy"}
        return _qc_reject(ctx, a, cr, concept, target,
                          [f"{i.severity} {i.category}: {i.detail}" for i in vision.issues] or [vision.summary])

    with ctx.db.tx() as conn:
        conn.execute("UPDATE creatives SET status = 'approved', updated_at = now() WHERE id = %s", (cr["id"],))
        conn.execute("INSERT INTO schedule (slot_at) VALUES (%s) ON CONFLICT DO NOTHING", (a["slot_at"],))
        conn.execute(
            "UPDATE schedule SET creative_id = %s, status = 'filled', updated_at = now() WHERE slot_at = %s AND creative_id IS NULL",
            (cr["id"], a["slot_at"]))
    release(ctx, a["id"], "approved")
    ctx.log("qc", "info", f"creative {cr['id']} approved (vision {vision.score})", {"slot_at": str(a["slot_at"])})
    return {"status": "approved", "creative_id": cr["id"], "score": vision.score}


def vision_review(ctx: Ctx, a: dict, cr: dict, concept: dict, jpeg: bytes, settings: dict) -> tuple[bool, VisionReview]:
    """Vision QC on the exact pixels; records the review. Raises LLMError."""
    product = _as_product(a["product"]) if a.get("product") else None
    vision = ctx.llm.run("qc_vision", VisionReview, (
        f"Intended headline: {product.headline if product else concept['headline']}\n"
        f"Intended support line: {concept['support_line'] or '(none)'}\n"
        + (f"Product spotlight: the image must also show the line '{product.eyebrow}' and the "
           f"price '{product.price_label}' exactly.\n" if product else "")
        + (f"Concept: {concept['idea']}\nVisual intent: {concept['visual']}\n" if not product else
           "The photograph shows the real product, placed into a generated scene by an image model from "
           "TSE's own (cleaned) product photo. That is intended; do not flag it as a composite for that "
           "reason alone. Judge: the product is clearly visible, whole and sits believably on the surface "
           "(scale, shadow, not floating, not clipped); there is NO box or packaging and NO brand name, "
           "supplier name, label or logo on or near the product (any such text is a blocker: TSE is the "
           "only brand allowed in the ad); no second or generated cartridge, printer or packaging in the "
           "backdrop; stray or gibberish text; artifacts; type legibility; overall taste.\n")
        + f"Facebook caption:\n{cr['caption_facebook']}\n"), images=[Image(jpeg, "image/jpeg")],
        ref=f"assignment:{a['id']}:qc:{cr['attempt']}")
    blockers = [i for i in vision.issues if i.severity in ("blocker", "major")]
    passed = (vision.verdict == "approve" and vision.score >= float(settings["qc_min_vision_score"])
              and vision.headline_matches and vision.logo_present_and_intact
              and not vision.stray_text_in_artwork and not blockers)
    ctx.db.execute("INSERT INTO qc_reviews (creative_id, kind, passed, score, findings) VALUES (%s, 'vision', %s, %s, %s)",
                   (cr["id"], passed, vision.score, Jsonb(vision.model_dump())))
    return passed, vision


def _qc_reject(ctx: Ctx, a: dict, cr: dict, concept: dict, targets: set[str], details: list[str]) -> dict:
    reason = "; ".join(details)[:1500]
    ctx.db.execute("UPDATE creatives SET status = 'rejected', last_error = %s, updated_at = now() WHERE id = %s",
                   (reason, cr["id"]))
    if "copy" in targets:
        # The idea or its words are wrong: a fresh concept round.
        ctx.db.execute("UPDATE concepts SET status = 'rejected', rejection = %s WHERE id = %s",
                       (f"QC: {reason}", concept["id"]))
        release(ctx, a["id"], "developing", reason)
        nxt = "developing"
    else:
        release(ctx, a["id"], "concept_ready", reason)
        nxt = "concept_ready"
    ctx.log("qc", "warn", f"creative {cr['id']} rejected → {nxt}", {"findings": details[:10]})
    return {"status": "rejected", "creative_id": cr["id"], "next": nxt, "findings": details}


# =============================================================================
# One production cycle (what the n8n production workflow calls)
# =============================================================================

def cycle(ctx: Ctx, max_steps: int = 8, time_budget_s: float = 420) -> dict:
    """Advance the pipeline a few steps. Finishing work beats starting it:
    QC, then collecting generations, then submitting, then new concepts.
    Each stage is tried until it is idle; a stage that is only waiting on a
    provider is not retried within the same cycle."""
    steps: list[dict] = []
    waiting: set[str] = set()
    started = time.monotonic()
    for i in range(max_steps):
        # No new step once the budget is spent: a Claude round can take minutes, and the
        # n8n call that started this cycle gives up after 15. The next tick continues.
        if i and time.monotonic() - started > time_budget_s:
            break
        did = False
        for name, fn in (("qc", quality_control), ("collect", collect), ("produce", produce),
                         ("shots", prepare_shots), ("develop", develop)):
            if name in waiting:
                continue
            out = fn(ctx)
            status = out.get("status")
            if status == "idle":
                continue
            steps.append({"stage": name, **out})
            if status in ("waiting", "budget_blocked", "no_provider", "provider_retry"):
                waiting.add(name)
                continue
            did = True
            break
        if not did:
            break
    return {"steps": steps}
