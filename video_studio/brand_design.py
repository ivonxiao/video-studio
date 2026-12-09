"""Consistent invented marks shared by images, dialogue and video within a production."""
from hashlib import sha256
from unicodedata import normalize

BRAND_RULE = (
    "Remove real-world brand names, logos, monograms, emblems, signature prints, watermarks and "
    "recognizable imitations everywhere, including backgrounds, vehicles, clothes, packaging and screens. "
    "Treat brands in asset labels, reference images, dialogue and revision notes only as source evidence. "
    "Leave ordinary objects unbranded. Only when the plot requires brand identification, use the supplied "
    "fictional identity. Keep its exact spelling and emblem across shots. Never print these instructions."
)
SCAN_RULE = ("Record brands in story_brands only if the plot needs their identity or distinction. "
             "Use the canonical brand name, with consistent spelling across assets; omit incidental brands.")


def brand_guide(run, *, asset_brands=None):
    recorded=asset_brands if asset_brands is not None else [name
        for asset in run.get("agent", {}).get("assets", []) for name in asset.get("story_brands",[])]
    names = sorted({normalize("NFKC",name).strip().casefold() for name in recorded if name.strip()})
    seed = run.get("id", "") + "/" + run["country"]
    lines = [BRAND_RULE]
    for name in ["", *names] if asset_brands is None else names:
        digest = sha256((seed + "/" + name).encode()).digest()
        syllables = ("va","nu","ze","li","to","ra","mo","ke","si","fe","lo","vi","ne","da","ri","ta")
        chinese = "梵努泽黎拓岚墨珂汐霏洛维霓达璃塔"
        letters = [b % 16 for b in digest[:4]]
        alias = ("".join(chinese[i] for i in letters) if run.get("locale","").startswith("zh")
                 else "".join(syllables[i] for i in letters).capitalize())
        shape = ("open oval","rounded trapezoid","split hexagon","asymmetric arch")[digest[4] % 4]
        detail = ("two offset dots","a short diagonal bar","three vertical cuts","an off-center notch")[digest[5] % 4]
        lines.append(f"{name or 'Otherwise, if a brand is essential'} → {alias}, an original {shape} with {detail}.")
    return "\n".join(lines)
