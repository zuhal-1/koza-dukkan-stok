import io
import uuid
import hashlib
import re
from datetime import datetime, timezone, timedelta
import base64
import json
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import pandas as pd
import streamlit as st
from supabase import create_client

st.set_page_config(page_title="Koza Dükkan Stok Paneli", page_icon="📦", layout="wide")

CHANNELS = {
    "trendyol": "Trendyol", "hepsiburada": "Hepsiburada", "n11": "N11",
    "amazon": "Amazon", "pttavm": "PTT AVM", "pazarama": "Pazarama",
    "ecza1": "Ecza1", "farmazon": "Farmazon", "ciceksepeti": "ÇiçekSepeti",
    "shopier": "Shopier", "trendyol_esare": "Trendyol E Sare Kozmetik"
}
LABELS = {
    "sku": "İç SKU", "barcode": "Barkod", "name": "Ürün Adı",
    "brand": "Marka", "category": "Kategori", "variant": "Varyant",
    "stock": "Merkez Stok", "cost": "Alış Fiyatı", "vat": "KDV (%)",
    "min_stock": "Minimum Stok", "description": "Açıklama",
    **{k: v + " Fiyatı" for k, v in CHANNELS.items()}
}
FIELDS = list(LABELS)
BASIC = ["name", "barcode", "stock", "cost"]
ALIASES = {
    "sku": ["İç SKU", "SKU", "Ürün Kodu", "Stok Kodu"],
    "barcode": ["Barkod", "Orijinal Barkod / GTIN", "GTIN"],
    "name": ["Ürün Adı", "Ürün adı", "Urun Adi"],
    "brand": ["Marka"], "category": ["Kategori"],
    "variant": ["Varyant", "Renk / Varyant"],
    "stock": ["Merkez Stok", "Stok", "Adet", "Depo Stoğu", "Depo Stogu"],
    "cost": ["Alış Fiyatı", "Ürünün alış fiyatı", "Alis Fiyati"],
    "vat": ["KDV (%)", "KDV"],
    "min_stock": ["Minimum Stok", "Minimum stok uyarısı"],
    "description": ["Açıklama", "Ürün açıklaması"],
    **{k: [v + " Fiyatı", v + " satış fiyatı", v + " Satış Fiyatı"] for k, v in CHANNELS.items()}
}
ALIASES["trendyol"].append("Trendyol Fiyati")
ALIASES["amazon"].append("Amazon Türkiye Fiyatı")
INT_MAX = 2147483647
