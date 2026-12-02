"""Product shots: the real cartridge, without the supplier.

The store's photos are supplier stock: the supplier's box, logo, a "Pages"
banner and label stickers on the cartridge itself. TSE ads may show the
product but never the supplier, so each photo is

1. cleaned by an image-edit model (box, banner, logos and stickers removed,
   the cartridge kept as it is, on pure white),
2. cut out by a background-removal model (BiRefNet), and trimmed here,
3. checked by vision for any packaging, text, logo, damage or artefacts,

once per product, and cached as a transparent PNG. A product whose photo
fails is never spotlighted.
"""

from __future__ import annotations

import io

from PIL import Image

CLEAN_MODEL = "fal-ai/nano-banana-2/edit"
CLEAN_COST_USD = 0.08  # per image at 1K
MATTE_MODEL = "fal-ai/birefnet/v2"
MATTE_COST_USD = 0.002  # billed per compute second; about one second
CLEAN_PROMPT = (
    "Product photo cleanup. Keep ONLY the printer cartridge(s), toner(s) or ink bottle(s) exactly as they are: "
    "same shape, angle, colours and plastic details. Remove completely: any cardboard box or packaging, every "
    "logo, banner, caption and line of text, and every sticker or label on the product (including small green "
    "labels) - replace them with plain plastic matching the surrounding surface. No text, letters, numbers or "
    "logos anywhere in the image. Pure white (#FFFFFF) background, no shadow, no reflection, even soft studio "
    "light. The whole product fully in frame with a white margin around it."
)


COMPOSITE_COST_USD = CLEAN_COST_USD


def composite_prompt(text_zone: str) -> str:
    where = "lower third" if text_zone == "top" else "upper part"
    empty = "upper two thirds" if text_zone == "top" else "lower two thirds"
    return (
        "Place the product from the second image into the first photograph. Put that exact product on the main "
        f"surface in the {where} of the frame, near the centre, lying or standing flat and level, fully on the "
        "surface, at a realistic size for a printer cartridge in this scene, seen from the same camera angle and "
        "perspective as the surface. Match the scene's light and colour, with a natural contact shadow where it "
        "touches the surface. Keep the product's shape, proportions, colour and details exactly as in the second "
        "image; do not add any label, sticker, text, letters, numbers or logo to it. Leave everything else in the "
        f"first photograph unchanged and keep the {empty} empty. No text anywhere in the image."
    )


def data_uri(data: bytes, *, jpeg: bool = False) -> str:
    """Inline an image for fal (our media store does not serve plates or cut-outs)."""
    import base64
    if jpeg:
        img = Image.open(io.BytesIO(data)).convert("RGB")
        out = io.BytesIO()
        img.save(out, "JPEG", quality=90)
        data, mime = out.getvalue(), "image/jpeg"
    else:
        mime = "image/png"
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def composite_payload(plate: bytes, cutout: bytes, text_zone: str) -> dict:
    return {"prompt": composite_prompt(text_zone),
            "image_urls": [data_uri(plate, jpeg=True), data_uri(cutout)],
            "aspect_ratio": "4:5", "output_format": "png"}


class CutoutError(ValueError):
    pass


def clean_payload(source_url: str) -> dict:
    return {"prompt": CLEAN_PROMPT, "image_urls": [source_url], "aspect_ratio": "4:3", "output_format": "png"}


def matte_payload(image_url: str) -> dict:
    return {"image_url": image_url}


def crop_to_alpha(data: bytes, *, min_share: float = 0.03, pad: int = 6) -> bytes:
    """Trim a background-removed RGBA image to the object, refusing an empty
    or tiny matte (the remover found nothing worth showing)."""
    img = Image.open(io.BytesIO(data)).convert("RGBA")
    alpha = img.getchannel("A")
    bbox = alpha.point(lambda v: 255 if v > 24 else 0).getbbox()
    if not bbox:
        raise CutoutError("background removal left nothing")
    x0, y0, x1, y1 = bbox
    share = (x1 - x0) * (y1 - y0) / (img.width * img.height)
    if share < min_share:
        raise CutoutError(f"object too small ({share:.1%} of the frame)")
    if alpha.point(lambda v: 255 if v < 8 else 0).getbbox() is None:
        raise CutoutError("background removal removed nothing")
    img = img.crop((max(0, x0 - pad), max(0, y0 - pad), min(img.width, x1 + pad), min(img.height, y1 + pad)))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def as_png(data: bytes, max_side: int = 1200) -> bytes:
    """Any photo as a modest PNG, for a vision call."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.thumbnail((max_side, max_side))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def on_grey(cutout: bytes) -> bytes:
    """The cut-out on mid grey, as vision sees it: halos, leftover white and
    shadows show up there and would hide on white."""
    fg = Image.open(io.BytesIO(cutout)).convert("RGBA")
    pad = 40
    bg = Image.new("RGBA", (fg.width + 2 * pad, fg.height + 2 * pad), (128, 128, 128, 255))
    bg.alpha_composite(fg, (pad, pad))
    out = io.BytesIO()
    bg.convert("RGB").save(out, "PNG")
    return out.getvalue()
