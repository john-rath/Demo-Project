"""Stores, brands and the POS pilot list, shared by the cloud POS and the Xstore lanes."""

import os

PILOT_BRANDS = tuple(b.strip() for b in os.getenv("POS_PILOT_BRANDS", "chicos,soma,whbm").split(",") if b.strip())
# Same store ids as the storefront's pick-up stores and the NDM sample stores
# (docker/retail_network/roster.py).
STORES = {"ann-taylor": ("AT-0112", "Short Hills, NJ"), "loft": ("LOFT-1427", "Schaumburg, IL"),
          "talbots": ("TAL-0583", "Scottsdale, AZ"), "chicos": ("CHS-0031", "Fort Myers, FL"),
          "whbm": ("WHBM-0764", "Dallas, TX"), "soma": ("SOMA-0218", "San Diego, CA"),
          "lane-bryant": ("LB-2039", "Atlanta, GA"), "haven-well-within": ("HWW-0007", "Nashville, TN")}
BRAND_NAMES = {"ann-taylor": "Ann Taylor", "loft": "LOFT", "talbots": "Talbots", "chicos": "Chico's",
               "whbm": "White House Black Market", "soma": "Soma", "lane-bryant": "Lane Bryant",
               "haven-well-within": "Haven Well Within"}
