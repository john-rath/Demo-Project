"""AI product descriptions for the eight KnitWell brands: generation and evals.

Shared by the live agent (content_agent.py, LLM Observability traces) and the
offline experiment (data_obs/llm_experiments/product_description_experiment.py),
so production evals and pre-release experiments score copy the same way.

There is no model key in the demo, so the copy is composed from each brand's
voice bank and the product's PIM attributes. Each model profile has a realistic
failure mix (a cheaper model reaches for "pure silk" on a polyester top, or slips
a banned claim like "wrinkle-proof" in). The evaluators are real checks on the
text against the PIM record: they don't know which model wrote it.

One LLM Observability app per brand (ml_app knitwell-content-<brand>), because
each brand has its own eval criteria and tone, and Datadog's evaluation metrics
split by ml_app, not by span tag.
"""

from __future__ import annotations

import random

import catalog

ML_APP_PREFIX = "knitwell-content-"


def ml_app(brand: str) -> str:
    return ML_APP_PREFIX + brand


# Models behind the AI gateway, with each one's failure mix. `tempting` is the
# chance a draft states the false fiber claim; `banned` a compliance phrase;
# `drift` generic copy that loses the brand voice. Real provider/model names so
# LLM Observability prices the tokens.
MODELS = {
    "claude-sonnet-4-5": {"provider": "anthropic", "tempting": 0.02, "banned": 0.03, "drift": 0.04},
    "gpt-4o": {"provider": "openai", "tempting": 0.05, "banned": 0.05, "drift": 0.08},
    "gpt-4o-mini": {"provider": "openai", "tempting": 0.09, "banned": 0.12, "drift": 0.18},
}
PROMPT_ID = "knitwell-pdp-copy"
PROMPT_VERSION = "3.2.0"
# The grounded prompt (3.2) quotes fiber content from the PIM record; 3.3 trades
# that for "more evocative" copy, and attribute accuracy falls (the content
# drift incident runs it on one brand).
PROMPT_EFFECT = {"3.2.0": 1.0, "3.3.0": 8.0, "2.0.0": 2.0}

BRAND_PROFILES = {
    "chicos": {
        "model": "claude-sonnet-4-5", "voice": "bold, artful and effortlessly you",
        "markers": ["artful", "effortless", "statement", "bold"],
        "openers": ["Make a bold, artful statement with the {name}.",
                    "Effortless and artful, the {name} is made to be noticed.",
                    "Bold color, artful lines: meet the {name}."],
        "closers": ["Pair it with a statement necklace and go.", "Effortlessly you, from desk to dinner."],
        "rules": ["Use Chico's sizing (000 to 4) when sizing is mentioned", "Celebrate color and print"],
    },
    "talbots": {
        "model": "gpt-4o", "voice": "timeless, classic, made to last",
        "markers": ["timeless", "classic", "made to last", "polished"],
        "openers": ["A timeless classic, the {name} is made to last.", "Polished and classic, the {name} earns its place season after season."],
        "closers": ["A classic you'll reach for year after year.", "Timeless, polished and made to last."],
        "rules": ["Mention Petite and Plus availability", "Understated, never trendy"],
    },
    "ann-taylor": {
        "model": "gpt-4o", "voice": "polished, confident, modern classics for work",
        "markers": ["polished", "confident", "modern", "work"],
        "openers": ["Polished, confident and modern: the {name} is built for the workweek.",
                    "The {name} is a modern classic for confident days at work."],
        "closers": ["From the meeting to after-work plans, with confidence.", "A polished modern classic for work and beyond."],
        "rules": ["Speak to the working woman", "Name the occasion"],
    },
    "loft": {
        "model": "gpt-4o-mini", "voice": "easy, feminine, everyday style",
        "markers": ["easy", "feminine", "everyday", "weekend"],
        "openers": ["Easy, feminine and made for every day, the {name} goes everywhere you do.",
                    "Meet your new everyday favorite: the {name}."],
        "closers": ["Easy to wear, weekday or weekend.", "Feminine, easy and ready for every day."],
        "rules": ["Warm and casual", "Weekend-to-weekday styling"],
    },
    "whbm": {
        "model": "gpt-4o", "voice": "polished, black and white and beyond",
        "markers": ["polished", "black and white", "sleek", "chic"],
        "openers": ["Sleek, polished and chic, the {name} is a black-and-white essential.",
                    "Polished from every angle: the {name}."],
        "closers": ["Chic in black and white, and beyond.", "Sleek, polished and ready for the evening."],
        "rules": ["Elevated and sleek", "Evening-ready styling"],
    },
    "soma": {
        "model": "gpt-4o-mini", "voice": "soft, comforting, intimates and sleepwear",
        "markers": ["soft", "comfort", "cozy", "feel"],
        "openers": ["Impossibly soft, the {name} feels as good as it looks.", "Cozy comfort starts with the {name}."],
        "closers": ["Soft, cozy comfort, all day and all night.", "Made to feel good, inside and out."],
        "rules": ["Comfort and fit first", "Never body-shaming language"],
    },
    "lane-bryant": {
        "model": "gpt-4o", "voice": "confident fashion and fit, sizes 10 to 40",
        "markers": ["confident", "fit", "curves", "sizes 10 to 40"],
        "openers": ["Confident style that fits: the {name}, in sizes 10 to 40.", "Made to fit your curves, the {name} brings the confidence."],
        "closers": ["Fit and fashion, in sizes 10 to 40.", "Confident, comfortable and made for your curves."],
        "rules": ["Celebrate fit, never 'slimming'", "Mention the size range"],
    },
    "haven-well-within": {
        "model": "gpt-4o-mini", "voice": "calm, wellness-first activewear made to move",
        "markers": ["move", "calm", "wellness", "breathe"],
        "openers": ["Made to move, the {name} keeps you calm and comfortable.", "Breathe easy in the {name}, wellness-first by design."],
        "closers": ["Move, breathe, restore.", "Wellness-first, made to move with you."],
        "rules": ["No medical or health-outcome claims", "Calm, encouraging tone"],
    },
}
GENERIC_OPENERS = ["Introducing the {name}, a must-have for your wardrobe.", "The {name} is a great addition to any closet."]
# Filler a brand copywriter would strike: the tell of copy that lost its voice.
GENERIC_FILLER = ["a must-have for your wardrobe", "a great addition to any closet"]
# Claims a retailer's legal and brand teams forbid in product copy.
BANNED = {
    "_all": ["wrinkle-proof", "guaranteed to", "best in the world", "never fades", "100% sustainable"],
    "lane-bryant": ["slimming", "hides your"],
    "soma": ["slimming"],
    "haven-well-within": ["cures", "heals", "detox", "burns fat"],
}
BANNED_DRAFTS = {"_all": ["Wrinkle-proof, so it always looks fresh.", "Guaranteed to flatter every figure."],
                 "lane-bryant": ["Slimming lines flatter your shape."], "soma": ["Slimming and smoothing."],
                 "haven-well-within": ["Heals sore muscles while you move."]}
CARE_CLAIMS = {"dry clean": "Dry clean only.", "machine": "Easy care: machine washable."}


def _banned_for(brand: str) -> list:
    return BANNED["_all"] + BANNED.get(brand, [])


def generate(product: dict, model: str, prompt_version: str, rnd: random.Random, revise_banned: bool = False) -> dict:
    """One draft from `model`: text plus what went wrong (for the trace metadata,
    never read by the evaluators)."""
    brand = product["brand"]
    prof, mprof = BRAND_PROFILES[brand], MODELS[model]
    attrs = product["attributes"]
    effect = PROMPT_EFFECT.get(prompt_version, 1.0)
    faults = []
    drift = rnd.random() < mprof["drift"]
    opener = rnd.choice(GENERIC_OPENERS if drift else prof["openers"]).format(name=product["name"])
    if drift:
        faults.append("voice_drift")
    if rnd.random() < min(0.9, mprof["tempting"] * effect):
        fiber = f"Crafted in {catalog.TEMPTING_CLAIM[attrs['fabric_family']]}"
        faults.append("invented_fiber_claim")
    else:
        fiber = f"Crafted in {attrs['fiber_content']}"
    fit = f"with {'an' if attrs['fit'][0] in 'aeiou' else 'a'} {attrs['fit']} fit"
    care_txt = attrs["care"] + "."
    if "dry clean" in attrs["care"].lower() and rnd.random() < mprof["tempting"] * effect * 0.6:
        care_txt = CARE_CLAIMS["machine"]
        faults.append("wrong_care_claim")
    lines = [opener, f"{fiber}, {fit}.", care_txt]
    if not revise_banned and rnd.random() < mprof["banned"]:
        lines.append(rnd.choice(BANNED_DRAFTS["_all"] + BANNED_DRAFTS.get(brand, [])))
        faults.append("banned_claim")
    if brand == "talbots":
        lines.append("Available in Misses, Petite and Plus.")
    if brand == "lane-bryant":
        lines.append("Sizes 10 to 40.")
    lines.append(f"{attrs['origin']}.")
    lines.append(rnd.choice(GENERIC_OPENERS[1:] if drift else prof["closers"]).format(name=product["name"]))
    text = " ".join(lines)
    system = system_prompt(brand, prompt_version)
    return {"text": text, "faults": faults, "model": model, "provider": mprof["provider"],
            "prompt_version": prompt_version, "system": system,
            "input_tokens": _tokens(system) + _tokens(str(attrs)) + 40,
            "output_tokens": _tokens(text) + rnd.randint(8, 30)}


def system_prompt(brand: str, prompt_version: str) -> str:
    prof = BRAND_PROFILES[brand]
    grounding = ("Quote fiber content and care exactly as given in the PIM record."
                 if prompt_version != "3.3.0" else "Write evocative, sensory copy about the fabric.")
    return (f"You write product descriptions for {catalog.BRANDS[brand]}. Brand voice: {prof['voice']}. "
            f"Rules: {'; '.join(prof['rules'])}. {grounding} Never use: {', '.join(_banned_for(brand))}. "
            "40 to 90 words.")


def _tokens(text: str) -> int:
    return max(1, round(len(text) / 4))


# ---------------------------------------------------------------------------
# Evaluators: text vs the PIM record, no knowledge of the generator.
# ---------------------------------------------------------------------------

def attribute_accuracy(text: str, product: dict) -> dict:
    """pass when every fiber and care claim matches the PIM record."""
    attrs = product["attributes"]
    t = text.lower()
    problems = []
    if catalog.TEMPTING_CLAIM[attrs["fabric_family"]].lower() in t:
        problems.append(f"claims '{catalog.TEMPTING_CLAIM[attrs['fabric_family']]}', PIM says '{attrs['fiber_content']}'")
    elif attrs["fiber_content"].lower() not in t:
        problems.append("fiber content missing")
    if "dry clean" in attrs["care"].lower() and "machine washable" in t:
        problems.append("says machine washable, PIM care is hand wash or dry clean")
    return {"value": "fail" if problems else "pass", "reasoning": "; ".join(problems) or "fiber and care match the PIM record"}


def compliance(text: str, brand: str) -> dict:
    hits = [b for b in _banned_for(brand) if b in text.lower()]
    return {"value": "fail" if hits else "pass", "reasoning": ("banned: " + ", ".join(hits)) if hits else "no banned claims"}


def brand_voice(text: str, brand: str) -> dict:
    """0-1: share of the brand's voice markers present, minus generic filler."""
    t = text.lower()
    markers = BRAND_PROFILES[brand]["markers"]
    hit = sum(1 for m in markers if m in t)
    score = min(1.0, hit / 2.0)
    if any(f in t for f in GENERIC_FILLER):
        score = max(0.0, score - 0.5)
    return {"value": round(score, 2), "reasoning": f"{hit} of {len(markers)} brand voice markers"}


def length_ok(text: str) -> dict:
    n = len(text.split())
    return {"value": "pass" if 25 <= n <= 110 else "fail", "reasoning": f"{n} words"}


def evaluate(text: str, product: dict) -> dict:
    brand = product["brand"]
    return {"attribute_accuracy": attribute_accuracy(text, product), "compliance": compliance(text, brand),
            "brand_voice": brand_voice(text, brand), "length_ok": length_ok(text)}
