"""Product shots: spotlights show the real cartridge, never the supplier's box or name."""

from __future__ import annotations

import io
from datetime import datetime

import pytest
from PIL import Image
from psycopg.types.json import Jsonb

from agency import pipeline, productshot
from agency.config import SAST
from agency.fakes import (
    FakeCatalogue,
    FakeFal,
    FakeLLM,
    synthetic_matte,
    synthetic_plate,
)
from agency.render import render
from agency.schemas import ShotCheck


@pytest.fixture
def monday(clock):
    clock.t = datetime(2026, 11, 2, 5, 0, tzinfo=SAST)
    return clock


def big_store(no_photo: set[int] = frozenset()) -> FakeCatalogue:
    from agency.catalogue import Product
    brands = ["Brother", "Canon", "HP", "Epson", "Kyocera", "Samsung"]
    return FakeCatalogue([Product(f"p-{i}", f"{brands[i % 6]} X{i}", f"SKU-{i}", brands[i % 6], "laser", True, 200 + i,
                                  image_url="" if i in no_photo else f"https://images.example/p-{i}.jpg")
                          for i in range(40)])


def first_spotlight(db):
    return db.one("SELECT * FROM assignments WHERE product IS NOT NULL ORDER BY slot_at LIMIT 1")


def drain_shots(ctx) -> list[dict]:
    out = []
    for _ in range(40):
        r = pipeline.prepare_shots(ctx)
        if r["status"] == "idle":
            return out
        out.append(r)
    raise AssertionError(f"prepare_shots never went idle: {out[-3:]}")


def test_crop_to_alpha_trims_to_the_object():
    png = productshot.crop_to_alpha(synthetic_matte())
    img = Image.open(io.BytesIO(png))
    assert img.mode == "RGBA" and img.width < 1200 and img.height < 896
    assert img.getchannel("A").getextrema() == (0, 255)


def test_crop_to_alpha_refuses_an_empty_matte():
    empty = io.BytesIO()
    Image.new("RGBA", (400, 300), (0, 0, 0, 0)).save(empty, "PNG")
    with pytest.raises(productshot.CutoutError):
        productshot.crop_to_alpha(empty.getvalue())
    opaque = io.BytesIO()
    Image.new("RGBA", (400, 300), (20, 20, 20, 255)).save(opaque, "PNG")
    with pytest.raises(productshot.CutoutError):
        productshot.crop_to_alpha(opaque.getvalue())


def test_render_stands_the_product_below_the_type():
    cut = productshot.crop_to_alpha(synthetic_matte())
    r = render(synthetic_plate(3), layout="spotlight", headline="Canon 054.", eyebrow="Compatible laser toner",
               price="R350", text_zone="top", product_image=cut)
    boxes = r.boxes
    assert "product" in boxes
    text_bottom = max(boxes[k].y + boxes[k].h for k in ("headline", "price", "logo"))
    assert boxes["product"].y >= text_bottom  # never under the type
    assert boxes["product"].y + boxes["product"].h <= r.height
    img = Image.open(io.BytesIO(r.jpeg)).convert("RGB")
    cx = boxes["product"].x + boxes["product"].w // 2
    cy = boxes["product"].y + boxes["product"].h // 2
    assert sum(img.getpixel((cx, cy))) < 150  # the dark cartridge itself is there
    assert r.contrast["price"] >= 4.5


def test_spotlight_is_not_written_until_its_photo_is_clean(make_ctx, db, monday):
    fal = FakeFal()
    ctx = make_ctx(catalogue=FakeCatalogue(), fal=fal)
    pipeline.ensure_planned(ctx)
    spot = first_spotlight(db)
    for _ in range(30):  # develop everything it may; the spotlight must wait
        if pipeline.develop(ctx)["status"] == "idle":
            break
    assert first_spotlight(db)["status"] == "new"
    assert not db.one("SELECT 1 AS x FROM concepts WHERE assignment_id = %s", (spot["id"],))

    results = drain_shots(ctx)
    assert {r["status"] for r in results} == {"shot_ready"}
    shot = db.one("SELECT * FROM product_shots WHERE handle = %s", (spot["product"]["handle"],))
    assert shot["status"] == "ready" and shot["source_url"] == spot["product"]["image_url"]
    models = [m for m, _ in fal.submitted]
    assert models[:2] == [productshot.CLEAN_MODEL, productshot.MATTE_MODEL]
    clean_input = fal.submitted[0][1]
    assert clean_input["image_urls"] == [spot["product"]["image_url"]]
    assert "box" in clean_input["prompt"] and "logo" in clean_input["prompt"]
    assert ctx.storage.exists(shot["asset"])
    ledger = db.one("SELECT sum(amount_usd) AS s FROM spend_ledger WHERE category = 'visual' AND ref LIKE %s",
                    (f"%shot:{spot['product']['handle']}",))
    assert float(ledger["s"]) == pytest.approx(productshot.CLEAN_COST_USD)

    pipeline.develop(ctx)
    assert first_spotlight(db)["status"] != "new"  # now it can be written


def test_a_photo_once_cleaned_is_reused(make_ctx, db, monday):
    fal = FakeFal()
    ctx = make_ctx(catalogue=FakeCatalogue(), fal=fal)
    pipeline.ensure_planned(ctx)
    drain_shots(ctx)
    n = len(fal.submitted)
    handle = first_spotlight(db)["product"]["handle"]
    db.execute("UPDATE assignments SET status = 'new' WHERE product->>'handle' = %s", (handle,))
    drain_shots(ctx)
    assert len(fal.submitted) == n


def test_rejected_photo_swaps_the_product(make_ctx, db, monday):
    bad = {"handle": None}

    def check(user, images):
        if bad["handle"] is None:
            bad["handle"] = "first"
            return ShotCheck(is_cartridge=True, packaging_visible=True, text_or_logo_visible=True,
                             damaged_or_dirty=False, looks_real=True, is_the_photographed_product=True, shows_the_right_quantity=True, issues=["supplier box behind the cartridge"],
                             verdict="reject")
        return ShotCheck(is_cartridge=True, packaging_visible=False, text_or_logo_visible=False,
                         damaged_or_dirty=False, looks_real=True, is_the_photographed_product=True, shows_the_right_quantity=True, issues=[], verdict="use")

    ctx = make_ctx(llm=FakeLLM(db, script={"shot_check": check}), catalogue=big_store())
    pipeline.ensure_planned(ctx)
    before = first_spotlight(db)
    results = drain_shots(ctx)
    assert results[0]["status"] == "product_swapped" and results[0]["from"] == before["product"]["handle"]
    rejected = db.one("SELECT * FROM product_shots WHERE handle = %s", (before["product"]["handle"],))
    assert rejected["status"] == "rejected" and "supplier box" in rejected["reason"]
    after = db.one("SELECT * FROM assignments WHERE id = %s", (before["id"],))
    assert after["product"]["handle"] != before["product"]["handle"]
    assert after["status"] == "new"
    # A product whose photo failed is never picked again.
    used = {r["h"] for r in db.query("SELECT product->>'handle' AS h FROM assignments WHERE product IS NOT NULL")}
    assert before["product"]["handle"] not in used


def test_product_without_a_store_photo_is_swapped(make_ctx, db, monday):
    ctx = make_ctx(catalogue=big_store(no_photo=set(range(0, 40, 2))))  # every other product has no photo
    pipeline.ensure_planned(ctx)
    drain_shots(ctx)
    failed = {r["handle"] for r in db.query("SELECT handle FROM product_shots WHERE status = 'failed'")}
    assert failed and all(int(h.split("-")[1]) % 2 == 0 for h in failed)
    live = db.query("SELECT product->>'handle' AS h, status FROM assignments WHERE product IS NOT NULL")
    assert live and all(int(r["h"].split("-")[1]) % 2 == 1 for r in live)  # only products with a photo


def test_provider_failure_returns_the_reservation(make_ctx, db, monday):
    ctx = make_ctx(catalogue=FakeCatalogue(), fal=FakeFal(fail_submit=True))
    pipeline.ensure_planned(ctx)
    handle = first_spotlight(db)["product"]["handle"]
    pipeline.prepare_shots(ctx)
    row = db.one("SELECT * FROM product_shots WHERE handle = %s", (handle,))
    assert row["status"] == "failed"
    net = db.one("SELECT coalesce(sum(amount_usd), 0) AS s FROM spend_ledger WHERE category = 'visual' AND ref LIKE %s",
                 (f"%shot:{handle}",))
    assert float(net["s"]) == 0


def _old_style_spotlight(make_ctx, db, **kw):
    """An approved spotlight as made before product shots: no product in the image."""
    from tests.test_spotlights import _approve_first_spotlight
    ctx = make_ctx(catalogue=FakeCatalogue(), **kw)
    pipeline.ensure_planned(ctx)
    cr = _approve_first_spotlight(ctx, db)
    a = db.one("SELECT * FROM assignments WHERE id = %s", (cr["assignment_id"],))
    concept = db.one("SELECT * FROM concepts WHERE id = %s", (cr["concept_id"],))
    r = pipeline.render_creative(ctx.storage.read(cr["raw_asset"]), a, concept, cr["art_brief"], cr["layout"], None)
    key, digest = ctx.storage.put(f"final/old-{cr['id']}", r.jpeg, "jpg")
    plate = cr["art_brief"]["composite"]["plate"]
    db.execute("""UPDATE creatives SET final_asset = %s, final_sha256 = %s, raw_asset = %s,
                  art_brief = (art_brief - 'composite') || %s WHERE id = %s""",
               (key, digest, plate, Jsonb({"render": r.meta()}), cr["id"]))
    db.execute("DELETE FROM product_shots")
    return ctx, db.one("SELECT * FROM creatives WHERE id = %s", (cr["id"],))


def test_retrofit_adds_the_product_and_keeps_the_ad(make_ctx, db, monday):
    ctx, cr = _old_style_spotlight(make_ctx, db)
    db.execute("UPDATE creatives SET human_approval = 'approved' WHERE id = %s", (cr["id"],))
    out = pipeline.retrofit_spotlights(ctx)
    mine = [o for o in out if o["creative_id"] == cr["id"]]
    assert mine and mine[0]["status"] == "product_added"
    after = db.one("SELECT * FROM creatives WHERE id = %s", (cr["id"],))
    assert after["art_brief"]["composite"]["done"]
    assert after["art_brief"]["composite"]["plate"] == cr["raw_asset"]  # placed into the same plate
    assert after["final_sha256"] != cr["final_sha256"]
    assert after["concept_id"] == cr["concept_id"]  # same copy
    assert after["caption_facebook"] == cr["caption_facebook"]
    assert after["human_approval"] is None  # the reviewer approved the old image, not this one
    assert pipeline.retrofit_spotlights(ctx) == []  # idempotent


def test_retrofit_remakes_an_ad_whose_photo_is_unusable(make_ctx, db, monday):
    def check(user, images):
        return ShotCheck(is_cartridge=True, packaging_visible=True, text_or_logo_visible=True,
                         damaged_or_dirty=False, looks_real=True, is_the_photographed_product=True, shows_the_right_quantity=True, issues=["supplier box"], verdict="reject")
    ctx, cr = _old_style_spotlight(make_ctx, db)
    ctx.llm.script["shot_check"] = check
    out = pipeline.retrofit_spotlights(ctx)
    mine = [o for o in out if o["creative_id"] == cr["id"]]
    assert mine and mine[0]["status"] == "remade"
    assert db.one("SELECT status FROM creatives WHERE id = %s", (cr["id"],))["status"] == "rejected"
    assert db.one("SELECT status FROM assignments WHERE id = %s", (cr["assignment_id"],))["status"] == "new"
    assert not db.one("SELECT 1 AS x FROM schedule WHERE creative_id = %s", (cr["id"],))


def test_a_picture_printed_on_the_box_is_not_the_product(make_ctx, db, monday):
    seen = []

    def check(user, images):
        seen.append(len(images or []))
        return ShotCheck(is_cartridge=True, packaging_visible=False, text_or_logo_visible=False,
                         damaged_or_dirty=False, looks_real=True, is_the_photographed_product=False, shows_the_right_quantity=True,
                         issues=["the original shows only a box; the cartridge was the picture printed on it"],
                         verdict="use")
    ctx = make_ctx(llm=FakeLLM(db, script={"shot_check": check}), catalogue=big_store())
    pipeline.ensure_planned(ctx)
    before = first_spotlight(db)
    pipeline.prepare_shots(ctx)
    assert seen and seen[0] == 2  # the check sees the original photo and the cut-out
    row = db.one("SELECT * FROM product_shots WHERE handle = %s", (before["product"]["handle"],))
    assert row["status"] == "rejected" and "printed on it" in row["reason"]
    assert db.one("SELECT product->>'handle' AS h FROM assignments WHERE id = %s", (before["id"],))["h"] \
        != before["product"]["handle"]


def test_an_empty_fal_account_pauses_without_blaming_the_product(make_ctx, db, monday):
    from agency.imagegen import GenerationError
    fal = FakeFal()

    def broke(model, payload):
        raise GenerationError('submit: HTTP 403 {"detail":"User is locked. Reason: Exhausted balance."}',
                              retryable=True)
    fal.submit = broke
    ctx = make_ctx(catalogue=big_store(), fal=fal)
    pipeline.ensure_planned(ctx)
    spot = first_spotlight(db)
    assert pipeline.prepare_shots(ctx)["status"] == "provider_retry"
    pipeline.prepare_shots(ctx)
    row = db.one("SELECT * FROM product_shots WHERE handle = %s", (spot["product"]["handle"],))
    assert row["status"] == "pending"  # not failed: the product did nothing wrong
    assert db.one("SELECT product->>'handle' AS h FROM assignments WHERE id = %s", (spot["id"],))["h"] \
        == spot["product"]["handle"]
    alerts = db.query("SELECT 1 FROM events WHERE level = 'alert' AND message LIKE 'fal account blocked%%'")
    assert len(alerts) == 1  # once, not every tick


def test_fal_client_treats_an_empty_account_as_retryable():
    import httpx

    from agency.imagegen import FalClient, GenerationError

    def handler(request):
        if "bad" in str(request.url):
            return httpx.Response(403, json={"detail": "Forbidden"})
        return httpx.Response(403, json={"detail": "User is locked. Reason: Exhausted balance. Top up your balance"})
    fal = FalClient("k")
    fal.http = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(GenerationError) as broke:
        fal.submit("fal-ai/x", {})
    assert broke.value.retryable
    with pytest.raises(GenerationError) as denied:
        fal.submit("fal-ai/bad", {})
    assert not denied.value.retryable


def test_the_product_is_placed_into_the_photograph_by_the_model(make_ctx, db, monday):
    from tests.test_spotlights import _approve_first_spotlight
    fal = FakeFal()
    ctx = make_ctx(catalogue=FakeCatalogue(), fal=fal)
    pipeline.ensure_planned(ctx)
    cr = _approve_first_spotlight(ctx, db)
    composites = [p for m, p in fal.submitted if m == productshot.CLEAN_MODEL and len(p["image_urls"]) == 2]
    assert composites
    plate_uri, cut_uri = composites[0]["image_urls"]
    assert plate_uri.startswith("data:image/jpeg;base64,") and cut_uri.startswith("data:image/png;base64,")
    assert "lower third" in composites[0]["prompt"] and "do not add any label" in composites[0]["prompt"]
    assert "product" not in cr["art_brief"]["render"]["boxes"]  # nothing pasted on top as well


def test_old_spend_on_a_post_does_not_block_its_product_photo(make_ctx, db, monday):
    ctx = make_ctx(catalogue=big_store())
    pipeline.ensure_planned(ctx)
    spot = first_spotlight(db)
    db.execute("""INSERT INTO spend_ledger (category, provider, model, amount_usd, kind, ref)
                  VALUES ('visual', 'fal', 'fal-ai/flux-2-pro', 0.33, 'reservation', %s)""",
               (f"assignment:{spot['id']}:job:999",))
    assert pipeline.prepare_shots(ctx)["status"] == "shot_ready"


def test_a_set_photo_for_a_single_cartridge_is_rejected(make_ctx, db, monday):
    asked = []

    def check(user, images):
        asked.append(user)
        return ShotCheck(is_cartridge=True, packaging_visible=False, text_or_logo_visible=False,
                         damaged_or_dirty=False, looks_real=True, is_the_photographed_product=True,
                         shows_the_right_quantity=False, issues=["four cartridges for a single black toner"],
                         verdict="use")
    ctx = make_ctx(llm=FakeLLM(db, script={"shot_check": check}), catalogue=big_store())
    pipeline.ensure_planned(ctx)
    before = first_spotlight(db)
    pipeline.prepare_shots(ctx)
    assert before["product"]["title"] in asked[0]  # the check knows what is being sold
    row = db.one("SELECT * FROM product_shots WHERE handle = %s", (before["product"]["handle"],))
    assert row["status"] == "rejected" and "four cartridges" in row["reason"]


def test_support_line_and_price_hold_contrast_on_a_mid_tone_ground():
    """The scrim used to be sized for the headline colour only; a cyan support
    line on a mid-brown wall then read 3.9-4.1 and the ad was rejected."""
    from PIL import Image as PILImage
    ground = PILImage.new("RGB", (1088, 1360), (104, 88, 80))
    buf = io.BytesIO()
    ground.save(buf, "PNG")
    for accent in ("cyan", "lime", "none"):
        r = render(buf.getvalue(), layout="spotlight", headline="HP CC530A Black.", eyebrow="Compatible laser toner",
                   price="R350", support_line="Yes, someone still stocks toner for your older HP.",
                   text_zone="top", tone="dark", accent=accent)
        assert r.contrast["support"] >= 4.5 and r.contrast["price"] >= 4.5, (accent, r.contrast)
