"""The KnitWell storefront catalog, in Python.

Mirrors `products()` in docker/knitwell_storefront/static/index.html (same SKUs,
names and prices), so the Fabric PIM, the product-content agent and the store POS
all describe the products shoppers actually see. Each product also gets the PIM
attributes a real product record carries (fabric content, care, fit, origin):
the ground truth the description evaluators check the AI copy against.
"""

from __future__ import annotations

import re

BRANDS = {
    "ann-taylor": "Ann Taylor", "loft": "LOFT", "talbots": "Talbots", "chicos": "Chico's",
    "whbm": "White House Black Market", "soma": "Soma", "lane-bryant": "Lane Bryant",
    "haven-well-within": "Haven Well Within",
}
CATS = {
    "soma": ["Bras", "Sleepwear", "Loungewear", "Panties"],
    "haven-well-within": ["Leggings", "Tops", "Outerwear", "Wellness"],
}
DEFAULT_CATS = ["Dresses", "Tops", "Pants", "Jackets"]
NOUN = {"Dresses": "Dress", "Tops": "Top", "Pants": "Pant", "Jackets": "Jacket", "Bras": "Bra",
        "Sleepwear": "Sleep Set", "Loungewear": "Lounge Set", "Panties": "Brief", "Leggings": "Legging",
        "Outerwear": "Jacket", "Wellness": "Wellness Kit"}
ADJ = ["Linen-Blend", "Stretch", "Silky", "Ponte", "Cashmere-Blend", "Pleated", "Wrap", "Relaxed"]

# PIM ground truth per fabric family: (fiber content, care, fit). The "tempting"
# claim is the false one a weak model reaches for (silk for silky, pure cashmere
# for a blend), which the attribute-accuracy evaluator catches.
FABRIC = {
    "Linen-Blend": ("55% linen, 45% cotton", "Machine wash cold, line dry", "relaxed"),
    "Stretch": ("97% cotton, 3% spandex", "Machine wash cold, tumble dry low", "tailored"),
    "Silky": ("100% polyester", "Machine wash cold, hang dry", "fluid"),
    "Ponte": ("68% rayon, 27% nylon, 5% spandex", "Machine wash cold, lay flat to dry", "sleek"),
    "Cashmere-Blend": ("70% viscose, 20% nylon, 10% cashmere", "Hand wash cold or dry clean", "easy"),
    "Pleated": ("100% recycled polyester", "Machine wash cold, hang dry", "flowing"),
    "Wrap": ("95% viscose, 5% spandex", "Machine wash cold, lay flat to dry", "wrap"),
    "Relaxed": ("100% cotton", "Machine wash cold, tumble dry low", "relaxed"),
}
TEMPTING_CLAIM = {
    "Linen-Blend": "100% pure linen", "Stretch": "100% cotton", "Silky": "pure silk",
    "Ponte": "wool ponte", "Cashmere-Blend": "pure cashmere", "Pleated": "silk chiffon",
    "Wrap": "silk jersey", "Relaxed": "organic cotton",
}
ORIGIN = ("Imported", "Imported", "Made in Portugal", "Imported", "Made in Vietnam")


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower())


def cats_for(brand: str) -> list:
    return CATS.get(brand, DEFAULT_CATS)


def products(brand: str, cat: str) -> list:
    out = []
    for i, adj in enumerate(ADJ):
        fiber, care, fit = FABRIC[adj]
        out.append({
            "sku": f"{slug(brand)}-{slug(cat)}-{i}",
            "brand": brand,
            "name": f"{adj} {NOUN.get(cat, cat)}",
            "category": cat,
            "price": 49 + ((i * 17 + len(cat) * 7) % 90),
            "attributes": {"fabric_family": adj, "fiber_content": fiber, "care": care, "fit": fit,
                           "origin": ORIGIN[(i + len(cat)) % len(ORIGIN)]},
        })
    return out


def all_products() -> list:
    return [p for b in BRANDS for c in cats_for(b) for p in products(b, c)]


def find(sku: str):
    for p in all_products():
        if p["sku"] == sku:
            return p
    return None
