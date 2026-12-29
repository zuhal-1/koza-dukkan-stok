import io
import uuid
import hashlib
import re
from datetime import datetime, timezone, timedelta
import base64
import json
from urllib.parse import urlencode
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


def now():
    return datetime.now(timezone.utc).isoformat()


@st.cache_resource
def get_supabase():
    return create_client(st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_SECRET_KEY"])


def fetch_rows(sb):
    rows = []
    offset = 0
    while True:
        page = sb.table("products").select("*").is_("merged_into_sku", "null").order("name").order("sku").range(offset, offset + 499).execute().data
        rows.extend(page)
        if len(page) < 500:
            return rows
        offset += 500


def text(value):
    return "" if value is None or pd.isna(value) else str(value).strip()


def parse_number(value, field):
    raw = text(value).replace(",", ".")
    try:
        number = Decimal(raw)
        if not number.is_finite() or number < 0:
            raise ValueError
        if field in ("stock", "min_stock"):
            if number != number.to_integral_value() or number > INT_MAX:
                raise ValueError
            return int(number)
        places = 3 if field == "cost" else 2
        maximum = Decimal("999999999.999") if field == "cost" else (
            Decimal("100") if field == "vat" else Decimal("9999999999.99"))
        if number > maximum or number != number.quantize(Decimal(1).scaleb(-places)):
            raise ValueError
        return float(number)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{LABELS[field]}: geçerli, negatif olmayan sayı girin. Adetler tam sayı olmalı.")


def format_number(value, places=2):
    return "" if value is None or pd.isna(value) else f"{float(value):.{places}f}"


def new_sku(used):
    numbers = [int(m.group(1)) for s in used if (m := re.fullmatch(r"KD-(\d+)", s))]
    i = max(numbers, default=0) + 1
    while f"KD-{i:04d}" in used:
        i += 1
    return f"KD-{i:04d}"


def normalized_barcode(value):
    raw = text(value)
    # Excel bazen tam sayıları .0 ile getirir; baştaki sıfırlar korunur.
    if re.fullmatch(r"\d+\.0+", raw):
        return raw.split(".")[0]
    return raw


def decode_barcode_photo(photo_bytes):
    """Decode the user's captured photo only; never modify database records."""
    from PIL import Image, ImageOps
    import zxingcpp

    with Image.open(io.BytesIO(photo_bytes)) as photo:
        image = ImageOps.exif_transpose(photo).convert("RGB")
        results = zxingcpp.read_barcodes(image)
    return list(dict.fromkeys(
        normalized_barcode(result.text) for result in results
        if getattr(result, "valid", True) and normalized_barcode(result.text)
    ))


def stock_camera_input():
    if st.checkbox("📷 Telefon kamerasıyla barkod okut", key="stock_camera_enabled"):
        st.caption("Barkodu kadraja sığdır, net göründüğünde fotoğraf çek. Kamera izni istenirse izin ver.")
        photo = st.camera_input("Barkod fotoğrafı", key="stock_camera_photo")
        if photo is None:
            st.session_state.pop("stock_camera_digest", None)
            st.session_state.pop("stock_camera_result", None)
        else:
            photo_bytes = photo.getvalue()
            digest = hashlib.sha256(photo_bytes).hexdigest()
            if st.session_state.get("stock_camera_digest") != digest:
                st.session_state["stock_camera_digest"] = digest
                # Clear a previous product so an unreadable photo cannot select stale stock.
                st.session_state["stock_barcode"] = ""
                try:
                    codes = decode_barcode_photo(photo_bytes)
                    if len(codes) == 1:
                        st.session_state["stock_barcode"] = codes[0]
                        result = ("success", "Barkod okundu: " + codes[0])
                    elif len(codes) > 1:
                        result = ("warning", "Birden fazla barkod bulundu. Yalnızca ürün barkodunu kadraja alıp yeniden çek veya barkodu elle gir.")
                    else:
                        result = ("warning", "Barkod okunamadı. Işığı ve fotoğrafın netliğini kontrol edip tekrar dene.")
                except ImportError:
                    result = ("warning", "Kamera okuyucu paketi henüz kurulmamış. Manuel barkod girişi kullanılabilir.")
                except Exception:
                    result = ("warning", "Fotoğraf işlenemedi. Yeni fotoğraf çek veya barkodu elle gir.")
                st.session_state["stock_camera_result"] = result
            status = st.session_state.get("stock_camera_result")
            if status:
                (st.success if status[0] == "success" else st.warning)(status[1])
    else:
        st.session_state.pop("stock_camera_digest", None)
        st.session_state.pop("stock_camera_result", None)


def defaults():
    return {"brand": "", "category": "", "variant": "", "description": "",
            "stock": 0, "cost": 0.0, "vat": 20.0, "min_stock": 2,
            **{key: None for key in CHANNELS}}


def as_frame(rows):
    df = pd.DataFrame(rows).reindex(columns=FIELDS)
    for key in ["stock", "cost", "vat", "min_stock", *CHANNELS]:
        df[key] = pd.to_numeric(df[key], errors="coerce")
    return df


def find_products(rows, query):
    query = query.strip().casefold()
    return [r for r in rows if not query or any(query in text(r.get(k)).casefold()
                                                  for k in ("sku", "barcode", "name"))]


def pick_product(rows, key):
    if not rows:
        st.info("Ürün bulunamadı.")
        return None
    by_sku = {r["sku"]: r for r in rows}
    sku = st.selectbox("Ürün seç", list(by_sku), key=key,
                       format_func=lambda x: f"{by_sku[x]['name']} | {by_sku[x]['barcode']} | {x}")
    return by_sku[sku]


def conditional_update(sb, original, fields):
    if not fields:
        return True
    q = sb.table("products").update({**fields, "updated_at": now()}).eq("sku", original["sku"])
    # Aynı ürün başka oturumda güncellenmişse eski değerle üzerine yazma.
    if original.get("updated_at") is None:
        q = q.is_("updated_at", "null")
    else:
        q = q.eq("updated_at", original["updated_at"])
    if "stock" in fields:
        q = q.eq("stock", original.get("stock", 0))
    return bool(q.execute().data)


def save_change(sb, row, fields, message):
    try:
        if not conditional_update(sb, row, fields):
            st.error("Ürün başka bir oturumda değişmiş olabilir. Sayfayı yenileyip tekrar deneyin.")
            return
        st.session_state["notice"] = message
        st.rerun()
    except Exception:
        st.error("İşlem doğrulanamadı. Yeniden işlem yapmadan önce güncel kaydı kontrol edin.")


def stock_after(current, amount, operation):
    if amount < 1:
        raise ValueError("En az 1 adet girin.")
    new = current + amount if operation == "Stok girişi" else current - amount
    if new < 0 or new > INT_MAX:
        raise ValueError("Stok eksiye düşemez ve sayı geçerli aralıkta olmalıdır.")
    return new


def prepare_import(file, rows, allow_updates=False):
    sheet = pd.read_excel(file, sheet_name="Program_Yukleme", dtype=str, keep_default_na=False)
    sheet.columns = [str(c).replace("\xa0", " ").strip() for c in sheet.columns]
    cols = {k: next((c for c in [*aliases, k] if c in sheet.columns), None)
            for k, aliases in ALIASES.items()}
    if not cols["barcode"] or not cols["name"]:
        raise ValueError("Program_Yukleme sayfasında Barkod ve Ürün Adı sütunları gerekli.")
    by_sku = {r["sku"]: r for r in rows}
    by_barcode = {}
    for r in rows:
        by_barcode.setdefault(normalized_barcode(r.get("barcode")), []).append(r)
    used = set(by_sku)
    seen = set()
    seen_unspecified = set()
    inserts, updates, errors = [], [], []
    skipped = 0
    for i, row in sheet.iterrows():
        values = {k: text(row[c]) if c else "" for k, c in cols.items()}
        if not any(values.values()):
            continue
        try:
            barcode = normalized_barcode(values["barcode"])
            name = values["name"]
            if not barcode or not name:
                raise ValueError("Barkod ve ürün adı boş bırakılamaz.")
            sku = values["sku"]
            if sku:
                previous = by_sku.get(sku)
                if previous and normalized_barcode(previous.get("barcode")) != barcode:
                    raise ValueError("Bu SKU farklı barkoda ait. Kayıt değiştirilmedi.")
            else:
                if barcode in seen_unspecified:
                    raise ValueError("Aynı barkod dosyada tekrar ediyor; ayrı SKU belirtin.")
                seen_unspecified.add(barcode)
                matches = by_barcode.get(barcode, [])
                if len(matches) > 1:
                    raise ValueError("Barkod birden fazla üründe var; SKU belirtin.")
                previous = matches[0] if matches else None
                sku = previous["sku"] if previous else new_sku(used)
            if sku in seen:
                raise ValueError("Aynı SKU dosyada tekrar ediyor.")
            seen.add(sku)
            used.add(sku)
            if previous and not allow_updates:
                skipped += 1
                continue
            data = {"sku": sku, "barcode": barcode, "name": name}
            for key, value in values.items():
                if key in ("sku", "barcode", "name") or value == "":
                    continue
                data[key] = parse_number(value, key) if key in (
                    "stock", "cost", "vat", "min_stock", *CHANNELS) else value
            if previous:
                changed = {k: v for k, v in data.items() if k != "sku" and previous.get(k) != v}
                if changed:
                    updates.append((previous, changed))
                else:
                    skipped += 1
            else:
                inserts.append({**defaults(), **data})
        except ValueError as exc:
            errors.append(f"Excel satır {i + 2}: {exc}")
    return inserts, updates, errors, skipped


def apply_import(sb, inserts, updates):
    inserted = updated = conflicted = 0
    for start in range(0, len(inserts), 100):
        batch = [{**r, "updated_at": now()} for r in inserts[start:start+100]]
        # insert, upsert değil: mevcut SKU yanlışlıkla üzerine yazılmaz.
        result = sb.table("products").insert(batch).execute()
        if not result.data or len(result.data) != len(batch):
            raise RuntimeError("Yeni kayıt sayısı doğrulanamadı.")
        inserted += len(batch)
    for previous, fields in updates:
        if conditional_update(sb, previous, fields):
            updated += 1
        else:
            conflicted += 1
    return inserted, updated, conflicted


def excel_bytes(df):
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        df.rename(columns=LABELS).to_excel(writer, sheet_name="Program_Yukleme", index=False)
        ws = writer.sheets["Program_Yukleme"]
        # Barkod ve SKU'ları metin olarak koru, formül olarak yorumlama.
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, str) and cell.data_type == "f":
                    cell.data_type = "s"
        for key in ("sku", "barcode"):
            for col in range(1, len(df.columns) + 1):
                if df.columns[col-1] == key:
                    for cell in ws.iter_cols(min_col=col, max_col=col, min_row=2):
                        for c in cell:
                            c.number_format = "@"
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
    return out.getvalue()


def table(df, fields):
    st.dataframe(df[fields].rename(columns=LABELS), hide_index=True, use_container_width=True,
                 column_config={
                     "Ürün Adı": st.column_config.TextColumn(width="large"),
                     "Barkod": st.column_config.TextColumn(width="medium"),
                     "Merkez Stok": st.column_config.NumberColumn(format="%d"),
                     "Alış Fiyatı": st.column_config.NumberColumn(format="%.3f TL")
                 })


def product_form(sb, rows, original=None):
    editing = original is not None
    item = original or defaults()
    sku = item.get("sku", new_sku({r["sku"] for r in rows}))
    with st.form("edit_" + sku if editing else "new_product"):
        sku_value = st.text_input("İç SKU", value=sku, disabled=editing).strip()
        barcode = st.text_input("Barkod", value=text(item.get("barcode"))).strip()
        name = st.text_input("Ürün adı", value=text(item.get("name"))).strip()
        brand = st.text_input("Marka", value=text(item.get("brand"))).strip()
        category = st.text_input("Kategori", value=text(item.get("category"))).strip()
        variant = st.text_input("Varyant", value=text(item.get("variant"))).strip()
        cost = st.text_input("Alış fiyatı (TL)", value=format_number(item.get("cost"), 3))
        vat = st.text_input("KDV (%)", value=format_number(item.get("vat"), 2))
        minimum = st.number_input("Minimum stok", min_value=0, max_value=INT_MAX,
                                  value=int(item.get("min_stock") or 0), step=1)
        stock = None
        if not editing:
            stock = st.number_input("Başlangıç stoku", min_value=0, max_value=INT_MAX, value=0, step=1)
        desc = st.text_area("Açıklama", value=text(item.get("description")))
        same_barcode = st.checkbox("Aynı barkod başka SKU'da mevcutsa ayrı ürün olarak kaydetmeyi onaylıyorum.")
        submitted = st.form_submit_button("Değişiklikleri kaydet" if editing else "Yeni ürün ekle")
        if not submitted:
            return
        try:
            if not sku_value or not barcode or not name:
                raise ValueError("SKU, barkod ve ürün adı zorunludur.")
            if not editing and any(r["sku"] == sku_value for r in rows):
                raise ValueError("Bu SKU zaten kullanılıyor.")
            if (not editing or barcode != text(item.get("barcode"))) and not same_barcode and any(
                text(r.get("barcode")) == barcode and r["sku"] != sku_value for r in rows
            ):
                raise ValueError("Bu barkod başka SKU'da mevcut. Ayrı ürünse kutuyu onaylayın.")
            data = {"barcode": barcode, "name": name, "brand": brand, "category": category,
                    "variant": variant, "cost": parse_number(cost, "cost"), "vat": parse_number(vat, "vat"),
                    "min_stock": int(minimum), "description": desc}
            if editing:
                changed = {k: v for k, v in data.items() if item.get(k) != v}
                if changed:
                    save_change(sb, item, changed, "Ürün bilgileri kaydedildi.")
                else:
                    st.info("Değişiklik yok.")
            else:
                result = sb.table("products").insert({**defaults(), **data, "sku": sku_value,
                                                       "stock": int(stock), "updated_at": now()}).execute()
                if not result.data:
                    st.error("Kayıt doğrulanamadı. Ürün listesini kontrol edin.")
                    return
                st.session_state["notice"] = "Yeni ürün kaydedildi."
                st.rerun()
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Kayıt yapılamadı veya doğrulanamadı. Ürün listesini kontrol edin.")



# Trendyol V2: yalnızca GET. API anahtarları hiçbir zaman ekrana yazılmaz.
def trendyol_config(store="koza"):
    prefix = "TRENDYOL_ESARE_" if store == "esare" else "TRENDYOL_"
    try:
        seller = str(st.secrets[prefix + "SELLER_ID"]).strip()
        key = str(st.secrets[prefix + "API_KEY"]).strip()
        secret = str(st.secrets[prefix + "API_SECRET"]).strip()
    except Exception:
        raise ValueError(f"Streamlit Secrets bölümünde {prefix}SELLER_ID, {prefix}API_KEY ve {prefix}API_SECRET eksik.")
    if not seller.isdigit() or not key or not secret:
        raise ValueError("Trendyol Satıcı ID veya API bilgileri geçersiz görünüyor.")
    return seller, key, secret


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def trendyol_get(kind, params, store="koza"):
    seller, key, secret = trendyol_config(store)
    paths = {
        "products": f"/integration/product/sellers/{seller}/products/approved",
        "orders": f"/integration/order/sellers/{seller}/v2/orders",
    }
    token = base64.b64encode(f"{key}:{secret}".encode("utf-8")).decode("ascii")
    url = "https://apigw.trendyol.com" + paths[kind] + "?" + urlencode(params)
    req = Request(url, method="GET", headers={
        "Authorization": "Basic " + token,
        "User-Agent": f"{seller} - SelfIntegration",
        "Accept": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            data = json.load(response)
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            raise ValueError("Trendyol beklenen liste biçiminde yanıt vermedi.")
        return data
    except HTTPError as exc:
        code = exc.code
        if code == 401:
            message = "API key, API secret veya Satıcı ID bilgileri kabul edilmedi."
        elif code == 403:
            message = "Trendyol erişim izni vermedi. Entegrasyon yetkilerini kontrol edin."
        elif code == 429:
            message = "İstek sınırı aşıldı. Bir süre bekleyip tekrar deneyin."
        elif code == 400:
            message = "İstek parametreleri kabul edilmedi."
        else:
            message = "Trendyol servisi isteği tamamlayamadı."
        raise ValueError(f"HTTP {code}: {message}") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("Trendyol bağlantısı kurulamadı veya zaman aşımına uğradı.") from None
    except json.JSONDecodeError:
        raise ValueError("Trendyol geçerli JSON yanıtı döndürmedi.") from None


def trendyol_product_rows(data):
    result = []
    for content in data["content"]:
        for variant in content.get("variants") or []:
            stock = variant.get("stock") or {}
            price = variant.get("price") or {}
            result.append({
                "Barkod": text(variant.get("barcode")),
                "Trendyol ürün adı": text(content.get("title")),
                "Trendyol stok": stock.get("quantity"),
                "Trendyol satış fiyatı": price.get("salePrice"),
                "Komisyon (%)": variant.get("commission"),
                "Trendyol stok kodu": text(variant.get("stockCode")),
            })
    return result


def trendyol_order_rows(data):
    # Alıcı adı, adres, telefon, e-posta, kimlik vb. alınan yanıttan
    # ekrana veya oturum belleğine aktarılmaz.
    result = []
    for package in data["content"]:
        for line in package.get("lines") or []:
            result.append({
                "Sipariş no": text(package.get("orderNumber")),
                "Paket durumu": text(package.get("shipmentPackageStatus") or package.get("status")),
                "Barkod": text(line.get("barcode")),
                "Ürün adı": text(line.get("productName")),
                "Adet": line.get("quantity"),
                "Satır durumu": text(line.get("orderLineItemStatusName")),
            })
    return result


def match_trendyol(rows, entries, barcode_field="Barkod"):
    local = {}
    for r in rows:
        local.setdefault(normalized_barcode(r.get("barcode")), []).append(r)
    result = []
    for entry in entries:
        code = normalized_barcode(entry.get(barcode_field))
        candidates = local.get(code, []) if code else []
        match = candidates[0] if len(candidates) == 1 else None
        result.append({
            **entry,
            "Eşleşme": "Eşleşti" if match else ("Birden fazla SKU" if candidates else "Bulunamadı"),
            "İç SKU": match["sku"] if match else "",
            "Merkez stok": match.get("stock") if match else None,
        })
    return result


def trendyol_page(rows):
    st.subheader("Trendyol mağazaları")
    store=st.radio("Mağaza seç", ["koza","esare"], format_func=lambda x:
                  "Koza Dükkan" if x=="koza" else "E Sare Kozmetik",horizontal=True,key="ty_store")
    token="ty_"+store+"_"
    st.caption("Ortak merkez depo; ürün ve sipariş sorguları mağaza bazında ayrıdır.")
    st.info("Sadece okuma modu. Bu bölüm hiçbir siparişi işleme almaz; Trendyol veya merkez stok ve fiyatları değiştirmez.")
    try:
        trendyol_config(store)
        st.caption("Trendyol bağlantı bilgileri tanımlı. Bağlantıyı aşağıdaki butonlarla test edin.")
    except ValueError as exc:
        st.warning(str(exc))
        return

    st.subheader("1. İki ürün ile barkod eşleştirme")
    by_sku = {row["sku"]: row for row in rows}
    options = [sku for sku, row in by_sku.items() if text(row.get("barcode"))]
    selected = st.multiselect(
        "Merkez depodan en fazla iki ürün seç", options,
        max_selections=2,
        format_func=lambda sku: f"{by_sku[sku]['name']} | {by_sku[sku]['barcode']} | {sku}",
        key=token+"test_skus",
    )
    if st.button("Seçili ürünleri Trendyol'da sorgula", disabled=not selected):
        st.session_state.pop(token+"products", None)
        try:
            results = []
            for sku in selected:
                row = by_sku[sku]
                barcode = normalized_barcode(row.get("barcode"))
                data = trendyol_get("products", {"barcode": barcode, "page": 0, "size": 20},store)
                matches = [entry for entry in trendyol_product_rows(data) if normalized_barcode(entry["Barkod"]) == barcode]
                if matches:
                    for match in matches:
                        results.append({**match, "İç SKU": sku, "Merkez stok": row.get("stock"),
                                        "Sonuç": "Barkod eşleşti"})
                else:
                    results.append({"Barkod": barcode, "İç SKU": sku, "Merkez stok": row.get("stock"),
                                    "Sonuç": "Onaylı Trendyol ürünlerinde bulunamadı"})
            st.session_state[token+"products"] = results
            st.success("Ürün API bağlantısı başarılı.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Ürün yanıtı işlenemedi. Hiçbir kayıt değiştirilmedi.")
    if token+"products" in st.session_state:
        st.dataframe(pd.DataFrame(st.session_state[token+"products"]), hide_index=True, use_container_width=True)

    st.subheader("2. Onaylı ürünlerden örnek liste")
    if st.button("İlk 10 Trendyol ürün kaydını getir"):
        st.session_state.pop(token+"sample", None)
        try:
            data = trendyol_get("products", {"page": 0, "size": 10},store)
            st.session_state[token+"sample"] = (data.get("totalElements"), match_trendyol(rows, trendyol_product_rows(data)))
            st.success("Ürün API bağlantısı başarılı.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Ürün yanıtı işlenemedi.")
    if token+"sample" in st.session_state:
        total, sample = st.session_state[token+"sample"]
        if isinstance(total, int):
            st.caption(f"Toplam onaylı ürün kaydı bildirimi: {total}")
        if sample:
            st.dataframe(pd.DataFrame(sample), hide_index=True, use_container_width=True)
        else:
            st.info("İlk sayfada ürün bulunamadı.")

    st.subheader("3. Sipariş bağlantısını test et")
    st.caption("Son 7 günün ilk 20 paketi. Bu bir önizlemedir; eksiksiz sipariş listesi değildir.")
    if st.button("Son 7 günün siparişlerini örnekle"):
        st.session_state.pop(token+"orders", None)
        try:
            end = datetime.now(timezone.utc)
            start = end - timedelta(days=7)
            data = trendyol_get("orders", {
                "startDate": int(start.timestamp() * 1000),
                "endDate": int(end.timestamp() * 1000),
                "page": 0, "size": 20
            },store)
            st.session_state[token+"orders"] = (data.get("totalElements"), len(data["content"]),
                                             match_trendyol(rows, trendyol_order_rows(data)))
            st.success("Sipariş API bağlantısı başarılı.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Sipariş yanıtı işlenemedi.")
    if token+"orders" in st.session_state:
        total, count, orders = st.session_state[token+"orders"]
        st.caption(f"Getirilen paket: {count}" + (f" / Toplam {total}" if isinstance(total, int) else ""))
        if orders:
            st.dataframe(pd.DataFrame(orders), hide_index=True, use_container_width=True)
        else:
            st.info("Sorgulanan sayfada sipariş satırı bulunamadı.")




# Birikimli depo sayımı: gruplar aynı barkodu, partiler ayrı adet ve maliyeti temsil eder.
def group_key(barcode, sku):
    return "B:" + text(barcode) if text(barcode) else "S:" + sku


def count_fetch(sb, table_name, sid):
    result = []
    start = 0
    while True:
        page = sb.table(table_name).select("*").eq("session_id", sid).order(
            "id" if table_name == "koza_count_lots" else ("sku" if table_name == "koza_count_lines" else "group_key")
        ).range(start, start + 499).execute().data
        result.extend(page)
        if len(page) < 500:
            return result
        start += 500


def weighted_lots(lots):
    active = [x for x in lots if x.get("voided_at") is None]
    quantity = sum(int(x["quantity"]) for x in active)
    missing = any(x.get("unit_cost") is None and int(x["quantity"]) > 0 for x in active)
    total = sum((Decimal(str(x["unit_cost"])) * int(x["quantity"])
                 for x in active if x.get("unit_cost") is not None), Decimal(0))
    average = None if not quantity or missing else (total / quantity).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return quantity, average, None if missing else total, missing


def same_stamp(a, b):
    if a is None or b is None:
        return a is None and b is None
    return pd.to_datetime(a, utc=True) == pd.to_datetime(b, utc=True)


def count_v2_report(groups, lines, lots, rows, historical=False):
    products = {r["sku"]: r for r in rows}
    summaries = []
    for g in groups:
        key = g["group_key"]
        members = [l for l in lines if l["group_key"] == key]
        parts = [l for l in lots if l["group_key"] == key]
        qty, avg, total, missing = weighted_lots(parts)
        active = [l for l in parts if l.get("voided_at") is None]
        name = next((l["product_name"] for l in members if l["sku"] == g.get("canonical_sku")),
                    members[0]["product_name"] if members else key)
        stale = any(l["sku"] not in products or
                    group_key(products[l["sku"]].get("barcode"), l["sku"]) != key or
                    l.get("reference_stock") != products[l["sku"]].get("stock") or
                    not same_stamp(l.get("reference_updated_at"), products[l["sku"]].get("updated_at"))
                    for l in members) if g["completed"] and not historical else False
        if missing:
            status = "Alış fiyatı eksik"
        elif not active:
            status = "Sayılmadı"
        elif stale:
            status = "Yeniden doğrula"
        elif g["completed"]:
            status = "Tamamlandı"
        elif len(members) > 1:
            status = "SKU birleştirme onayı"
        else:
            status = "Sayım devam ediyor"
        summaries.append({
            "Grup": key, "Barkod": g.get("barcode") or "", "Ürün adı": name,
            "Merkez stok": sum(int((products.get(l["sku"]) or {}).get("stock") or 0) for l in members) if not historical else
                           sum(int(l.get("reference_stock") or 0) for l in members),
            "Sayılan adet": qty if active else None,
            "Ortalama alış fiyatı": float(avg) if avg is not None else None,
            "Toplam maliyet": float(total) if active and total is not None else None,
            "Kalacak SKU": g.get("canonical_sku") or "",
            "SKU sayısı": len(members), "Durum": status,
        })
    return summaries


def count_import_preview(file_bytes, sheet, groups, default_area):
    raw = pd.read_excel(io.BytesIO(file_bytes), sheet_name=sheet, dtype=str, keep_default_na=False)
    raw.columns = [str(c).replace("\xa0"," ").strip() for c in raw.columns]
    aliases = {"barcode": ["Barkod","Orijinal Barkod / GTIN","barcode","GTIN"],
               "quantity": ["Sayım Adedi","Sayılan Adet","Fiziksel Sayım","Adet","Stok","Merkez Stok","Depo Stoğu"],
               "cost": ["Alış Fiyatı","Birim Alış Fiyatı","Alış Fiyatı (TL)","Ürünün alış fiyatı","cost"],
               "area": ["Depo Bölümü","Bölüm","Raf","Alan"]}
    cols = {k: next((a for a in names if a in raw.columns), None) for k,names in aliases.items()}
    if not all(cols[k] for k in ("barcode","quantity","cost")):
        raise ValueError("Barkod, Sayım Adedi (veya Stok) ve Alış Fiyatı sütunları gerekli.")
    index = {text(g["barcode"]): g["group_key"] for g in groups if text(g.get("barcode"))}
    records, errors = [], []
    digest = hashlib.sha256(file_bytes).hexdigest()
    for i,row in raw.iterrows():
        if not any(text(row[c]) for c in cols.values() if c):
            continue
        try:
            code = normalized_barcode(row[cols["barcode"]])
            if code not in index:
                raise ValueError(f"Barkod sayıma dahil değil: {code}. Önce ürün kaydını ekle.")
            qty = parse_number(row[cols["quantity"]],"stock")
            v = text(row[cols["cost"]])
            if not v and qty>0:
                raise ValueError("Pozitif adet için alış fiyatı zorunlu.")
            cost = parse_number(v,"cost") if v else 0
            area = text(row[cols["area"]]) if cols["area"] else ""
            area = area or default_area.strip()
            if not area or len(area)>200:
                raise ValueError("Depo bölümü gerekli.")
            records.append({"group_key":index[code], "quantity":qty, "unit_cost":cost, "area":area,
                            "entry_key":f"excel:{digest}:{sheet}:{i+2}"[:150]})
        except ValueError as e:
            errors.append(f"Satır {i+2}: {e}")
    if len(records)>5000:
        errors.append("Bir dosyada en fazla 5000 sayım satırı aktarılabilir.")
    return records,errors


def count_v2_page(sb, rows):
    st.subheader("Birikimli Depo Sayımı")
    st.info("Aynı barkodun farklı raflarda bulunan adetleri ve alış fiyatları ayrı kaydedilir. Toplam adet ve ağırlıklı alış fiyatı hesaplanır. Merkez stok ve maliyet yalnızca son onayda değişir; Trendyol'a veri gönderilmez.")
    st.warning("Fiziksel giriş ve çıkışlar sayımı değiştirebilir. Sayılmış ürün hareket görürse ilgili sayım satırlarını düzelt; son onaydan önce depoyu kontrol et.")
    try:
        active = sb.table("koza_count_sessions").select("*").eq("status","open").limit(1).execute().data
        session = active[0] if active else None
    except Exception:
        st.error("Sayım tablolarına erişilemedi. Birikimli sayım SQL kurulumunu kontrol edin.")
        return
    if not session:
        try:
            previous = sb.table("koza_count_sessions").select("*").eq("status","applied").order("applied_at",desc=True).limit(1).execute().data
            if previous:
                pid = previous[0]["id"]
                old_groups = count_fetch(sb,"koza_count_groups",pid)
                if old_groups:
                    history = count_v2_report(old_groups,count_fetch(sb,"koza_count_lines",pid),count_fetch(sb,"koza_count_lots",pid),[],True)
                    st.download_button("Son tamamlanan sayım raporu",pd.DataFrame(history).to_csv(index=False).encode("utf-8-sig"),
                                       "koza_tamamlanan_sayim.csv","text/csv")
        except Exception:
            st.caption("Önceki sayım raporu getirilemedi.")
        if st.button("Birikimli depo sayımını başlat",disabled=not rows):
            try:
                sb.rpc("koza_count_v2_start").execute()
                st.rerun()
            except Exception:
                st.error("Sayım başlatılamadı. SQL kurulumunu ve bağlantıyı kontrol edin.")
        return

    sid = session["id"]
    try:
        groups = count_fetch(sb,"koza_count_groups",sid)
        lines = count_fetch(sb,"koza_count_lines",sid)
        lots = count_fetch(sb,"koza_count_lots",sid)
    except Exception:
        st.error("Birikimli sayım tabloları bulunamadı veya okunamadı.")
        return
    if not groups:
        st.write("Açık önceki sayım bulundu. Önceki adetler korunarak birikimli sisteme aktarılacak.")
        if st.button("Mevcut sayımı birikimli sisteme geçir"):
            try:
                sb.rpc("koza_count_v2_start").execute()
                st.rerun()
            except Exception:
                st.error("Geçiş tamamlanamadı. SQL kurulumunu kontrol edin.")
        return

    report = count_v2_report(groups,lines,lots,rows)
    products = {r["sku"]:r for r in rows}
    line_skus = {l["sku"] for l in lines}
    extra = set(products)-line_skus
    missing = line_skus-set(products)
    done = sum(r["Durum"]=="Tamamlandı" for r in report)
    a,b,c = st.columns(3)
    a.metric("Ürün / barkod grubu", len(groups))
    b.metric("Tamamlandı", f"{done}/{len(groups)}")
    c.metric("Sayılan toplam adet",sum(r["Sayılan adet"] or 0 for r in report))
    st.progress(done/len(groups) if groups else 0.0)
    if extra:
        st.warning(f"{len(extra)} yeni SKU sayıma henüz dahil değil.")
        if st.button("Yeni ürünleri sayıma ekle"):
            try:
                sb.rpc("koza_count_v2_start").execute()
                st.rerun()
            except Exception:
                st.error("Yeni ürünler eklenemedi.")
    if missing:
        st.error("Merkezde artık bulunmayan SKU var; nihai onay engellendi.")

    tabs=st.tabs(["Barkodla sayım", "Excel sayımı aktar", "Sayım raporu"])
    by_group={g["group_key"]:g for g in groups}
    by_report={r["Grup"]:r for r in report}
    with tabs[0]:
        q=st.text_input("Barkodu okut veya ürün adını yaz",key="v2_count_query").strip()
        choices=[r for r in report if q and (q.casefold() in r["Ürün adı"].casefold() or q==text(r["Barkod"]) or
                 any(q.casefold() in l["sku"].casefold() for l in lines if l["group_key"]==r["Grup"]))]
        if q and not choices:
            st.warning("Ürün sayıma dahil değil. Ürün Yönetimi'nden ekleyip yeni ürünleri sayıma ekleyin.")
        if choices:
            key=st.selectbox("Ürün",[r["Grup"] for r in choices],format_func=lambda k:
                f"{by_report[k]['Ürün adı']} | {by_report[k]['Barkod']}",key="v2_count_select")
            g=by_group[key]; info=by_report[key]
            group_lots=[t for t in lots if t["group_key"]==key]
            live=[t for t in group_lots if t.get("voided_at") is None]
            qty,avg,total,cost_missing=weighted_lots(group_lots)
            st.write(f"**{info['Ürün adı']}**")
            st.caption(f"Barkod: {info['Barkod']} · {info['Durum']}")
            a,b=st.columns(2)
            a.metric("Birikimli sayım",qty)
            b.metric("Ortalama alış fiyatı",f"{avg:.3f} TL" if avg is not None else "—")
            if cost_missing:
                st.warning("Önceki sayımda maliyeti bilinmeyen satır var. Aşağıdan birim fiyatı gir.")
            with st.form("lot_"+key,clear_on_submit=True):
                area=st.text_input("Depo bölümü / raf",placeholder="Örn. Arka depo, raf 2")
                amount=st.number_input("Bu bölümde bulunan adet (yoksa 0)",min_value=0,max_value=INT_MAX,value=None,step=1)
                cost=st.text_input("Bu partinin birim alış fiyatı (TL)",placeholder="Örn. 110,028")
                confirmed=st.checkbox("Bu adedi daha önce girmedim.")
                if st.form_submit_button("Sayıma ekle"):
                    try:
                        if amount is None or not area.strip() or not confirmed:
                            raise ValueError("Bölüm, adet ve onay zorunlu.")
                        cents=parse_number(cost,"cost") if cost.strip() else (0 if amount==0 else None)
                        if cents is None:
                            raise ValueError("Alış fiyatını girin.")
                        sb.rpc("koza_count_v2_add",{"p_session":sid,"p_group":key,"p_quantity":int(amount),
                           "p_cost":cents,"p_area":area.strip(),"p_key":"manual:"+str(uuid.uuid4())}).execute()
                        st.session_state["notice"]="Sayım partisi eklendi. Merkez stok değişmedi."
                        st.rerun()
                    except ValueError as e:
                        st.error(str(e))
                    except Exception:
                        st.error("Parti doğrulanamadı. Tekrar girmeden önce sayım geçmişini kontrol edin.")
            if group_lots:
                st.caption("Sayım geçmişi — iptal edilen kayıtlar toplamda yer almaz.")
                st.dataframe(pd.DataFrame([{"Bölüm":t["area"],"Adet":t["quantity"],"Birim alış fiyatı":t["unit_cost"],
                    "Durum":"İptal" if t.get("voided_at") else "Aktif"} for t in group_lots]),hide_index=True,use_container_width=True)
            if live:
                chosen=st.selectbox("Düzeltilecek sayım satırı",[t["id"] for t in live],
                    format_func=lambda i:next(f"{t['area']} | {t['quantity']} adet | {t.get('unit_cost')} TL" for t in live if t["id"]==i),
                    key="fix_"+key)
                with st.form("fix_form_"+key):
                    action=st.radio("İşlem",["Alış fiyatını düzelt","Yanlış satırı iptal et"],horizontal=True)
                    corrected=st.text_input("Yeni birim alış fiyatı (TL)")
                    chk=st.checkbox("Seçilen kayıt üzerinde bu işlemi onaylıyorum.")
                    if st.form_submit_button("Düzeltmeyi uygula"):
                        if not chk:
                            st.error("Önce onay kutusunu işaretle.")
                        else:
                            try:
                                if action=="Alış fiyatını düzelt":
                                    sb.rpc("koza_count_v2_cost",{"p_session":sid,"p_lot":chosen,
                                         "p_cost":parse_number(corrected,"cost")}).execute()
                                else:
                                    sb.rpc("koza_count_v2_void",{"p_session":sid,"p_lot":chosen}).execute()
                                st.rerun()
                            except ValueError as e:
                                st.error(str(e))
                            except Exception:
                                st.error("Düzeltme doğrulanamadı. Sayım geçmişine bak.")
            members=[l for l in lines if l["group_key"]==key]
            if members:
                choices_sku=[l["sku"] for l in members]
                st.subheader("Bu barkodu tamamla")
                if len(members)>1:
                    st.warning("Bu barkodun birden çok SKU'su var. Son onayda seçtiğin ana SKU kalır; diğer kayıtlar silinmez, arşivlenir ve aktif stokları sıfırlanır. Satış fiyatları korunur.")
                    st.dataframe(pd.DataFrame([{"SKU":l["sku"],"Ürün":l["product_name"],
                        "Merkez stok":products.get(l["sku"],{}).get("stock"),"Alış fiyatı":products.get(l["sku"],{}).get("cost")}
                        for l in members]),hide_index=True)
                with st.form("complete_"+key):
                    canonical=st.selectbox("Kalacak ana SKU",choices_sku,
                        index=choices_sku.index(g["canonical_sku"]) if g.get("canonical_sku") in choices_sku else 0)
                    verify=st.checkbox("Bu barkodun tüm depo bölümlerini saydım. Ana SKU seçimini de onaylıyorum.")
                    if st.form_submit_button("Bu barkodu tamamlandı işaretle",disabled=not live or cost_missing):
                        if not verify:
                            st.error("Tüm bölgeleri saydığını ve SKU seçimini onayla.")
                        else:
                            try:
                                sb.rpc("koza_count_v2_complete",{"p_session":sid,"p_group":key,"p_canonical":canonical}).execute()
                                st.rerun()
                            except Exception:
                                st.error("Tamamlama başarısız. Ürün listesini ve sayım satırlarını kontrol edin.")

    with tabs[1]:
        st.write("Önceden saydığın Excel'i aktar: Barkod, Sayım Adedi (veya Stok), Alış Fiyatı ve isteğe bağlı Depo Bölümü.")
        st.warning("Her satır ayrı fiziksel sayım partisi kabul edilir. Aynı barkod tekrarlanabilir; adetler toplanır. Aynı dosya tekrar yüklenirse satırları tekrar sayılmaz. Farklı kopya veya değiştirilmiş dosyada aynı fiziksel sayımı tekrar yükleme.")
        template=pd.DataFrame(columns=["Barkod","Sayım Adedi","Alış Fiyatı","Depo Bölümü"])
        buf=io.BytesIO()
        with pd.ExcelWriter(buf,engine="openpyxl") as w:
            template.to_excel(w,sheet_name="Sayim",index=False)
        st.download_button("Sayım Excel şablonunu indir",buf.getvalue(),"koza_sayim_sablonu.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        file=st.file_uploader("Fiziksel depo sayım Excel dosyası",type=["xlsx"],key="count_excel_file")
        default_area=st.text_input("Dosyada bölüm yoksa depo bölümü",placeholder="Örn. Ön depo")
        if file:
            try:
                contents=file.getvalue()
                names=pd.ExcelFile(io.BytesIO(contents)).sheet_names
                sheet=st.selectbox("Excel sayfası",names)
                items,errors=count_import_preview(contents,sheet,groups,default_area)
                existing={t["entry_key"] for t in lots}
                pending=[t for t in items if t["entry_key"] not in existing]
                st.write(f"Yeni parti: {len(pending)} · Daha önce kaydedilmiş: {len(items)-len(pending)} · Hata: {len(errors)}")
                if errors:
                    st.error("Hatalı satırlar var. Aktarım yapılmayacak.")
                    st.write("\n".join(errors[:30]))
                elif pending:
                    preview=[{**t,"Barkod":by_group[t["group_key"]]["barcode"]} for t in pending]
                    st.dataframe(pd.DataFrame(preview)[["Barkod","quantity","unit_cost","area"]].rename(columns={
                      "quantity":"Adet","unit_cost":"Birim alış fiyatı","area":"Depo bölümü"}),hide_index=True)
                    confirm=st.checkbox("Bu fiziksel sayımın daha önce girilmediğini kontrol ettim.")
                    if st.button("Bu sayım satırlarını ekle",disabled=not confirm):
                        try:
                            result=sb.rpc("koza_count_v2_import",{"p_session":sid,"p_lots":pending}).execute()
                            st.session_state["notice"]=f"{result.data} sayım partisi eklendi."
                            st.rerun()
                        except Exception:
                            st.error("Aktarım doğrulanamadı. Tekrar yüklemeden önce sayım raporunu kontrol edin.")
            except Exception:
                st.error("Excel okunamadı. Sütunları ve dosya biçimini kontrol edin.")

    with tabs[2]:
        filter_status=st.selectbox("Durum",["Tümü","Sayılmadı","Sayım devam ediyor","Alış fiyatı eksik","SKU birleştirme onayı","Yeniden doğrula","Tamamlandı"])
        shown=[r for r in report if filter_status=="Tümü" or r["Durum"]==filter_status]
        st.dataframe(pd.DataFrame(shown).drop(columns=["Grup"],errors="ignore"),hide_index=True,use_container_width=True)
        st.download_button("Barkod bazında sayım raporu indir",pd.DataFrame(report).drop(columns=["Grup"]).to_csv(index=False).encode("utf-8-sig"),
                           "koza_birikimli_sayim.csv","text/csv")
        lot_report=[{"Barkod":by_group[t["group_key"]].get("barcode"),"Bölüm":t["area"],"Adet":t["quantity"],
            "Alış fiyatı":t["unit_cost"],"İptal":bool(t.get("voided_at")),"Kayıt tarihi":t["created_at"]} for t in lots]
        st.download_button("Parti geçmişi indir",pd.DataFrame(lot_report).to_csv(index=False).encode("utf-8-sig"),
                           "koza_sayim_partileri.csv","text/csv")
        st.warning("Sadece bütün depo bölümleri gerçekten sayıldıysa tek SKU'lu ve fiyatı eksiksiz grupları topluca tamamlandı olarak işaretle. Çift SKU'lu gruplar ayrı onay ister.")
        if st.checkbox("Tek SKU'lu girilmiş sayımların tüm bölümlerini kontrol ettim."):
            if st.button("Uygun tek SKU'lu sayımları tamamlandı işaretle"):
                try:
                    sb.rpc("koza_count_v2_complete_unique",{"p_session":sid}).execute()
                    st.rerun()
                except Exception:
                    st.error("Toplu tamamlama başarısız. Ürün listesini tekrar kontrol edin.")

    st.subheader("Nihai sayım onayı")
    ready=bool(report) and done==len(report) and not extra and not missing
    if not ready:
        st.info("Tüm barkodlar tamamlanmadan merkez stok ve alış fiyatı değiştirilemez.")
        return
    totalqty=sum(r["Sayılan adet"] or 0 for r in report)
    costtotal=sum(r["Toplam maliyet"] or 0 for r in report)
    merged=sum(r["SKU sayısı"]-1 for r in report)
    st.write(f"Yeni toplam stok: {totalqty} adet · Toplam sayım maliyeti: {costtotal:,.2f} TL · Arşivlenecek mükerrer SKU: {merged}")
    st.warning("Bu işlem merkez stokları ve ağırlıklı alış fiyatlarını günceller. Mükerrer SKU'lar arşivlenir, satış fiyatları korunur. Sıfır adetli ürünün eski alış fiyatı korunur. Trendyol'a veri gönderilmez.")
    with st.form("final_v2_"+sid):
        chk=st.checkbox("Tüm depo alanlarının sayıldığını, hareketlerin kontrol edildiğini ve varsa ana SKU seçimlerini onaylıyorum.")
        phrase=st.text_input("Onay için SAYIMI ONAYLIYORUM yaz")
        if st.form_submit_button("Merkez stok ve alış fiyatlarını uygula"):
            if not chk or phrase.strip()!="SAYIMI ONAYLIYORUM":
                st.error("İki onay koşulu da gerekli.")
            else:
                try:
                    result=sb.rpc("koza_count_v2_apply",{"p_session":sid}).execute()
                    st.session_state["notice"]="Sayım onaylandı. Merkez stok ve alış maliyeti güncellendi; Trendyol değişmedi."
                    st.rerun()
                except Exception:
                    st.error("Sayım uygulanamadı veya sonuç doğrulanamadı. Değişen kayıtları kontrol edin; SQL eksik/stok değişen sayımın uygulanmasını engeller.")


def main():
    try:
        sb = get_supabase()
        rows = fetch_rows(sb)
        df = as_frame(rows)
    except Exception:
        st.error("Veritabanına bağlanılamadı. Secrets ve bağlantı ayarlarını kontrol edin.")
        st.stop()

    st.title("📦 Koza Dükkan")
    st.caption("Stok ve ürün yönetimi · 10 pazaryeri · 11 satış kanalı")
    st.info("Pazaryeri API bağlantıları henüz kurulmadı. Buradaki değişiklikler yalnızca merkezi veritabanına kaydedilir.")
    if "notice" in st.session_state:
        st.success(st.session_state.pop("notice"))
    page = st.radio("Menü", ["Genel Bakış", "Ürünler", "Ürün Yönetimi", "Fiyat Yönetimi",
                            "Stok Yönetimi", "Excel Aktarımı", "Depo Sayımı", "Trendyol"], horizontal=True, label_visibility="collapsed")
    low = df[df["stock"].fillna(0) <= df["min_stock"].fillna(2)]

    if page == "Genel Bakış":
        a, b, c = st.columns(3)
        a.metric("Ürün sayısı", len(rows))
        b.metric("Toplam merkez stok", int(df["stock"].fillna(0).sum()))
        c.metric("Minimum stok seviyesinde", len(low))
        st.subheader("Kritik stok uyarıları")
        if low.empty:
            st.success("Kritik stokta ürün bulunmuyor.")
        else:
            table(low, ["name", "barcode", "stock", "min_stock"])

    elif page == "Ürünler":
        q = st.text_input("Ürün adı, barkod veya SKU ara")
        only_low = st.checkbox("Sadece kritik stoktaki ürünler")
        found = as_frame(find_products(rows, q))
        if only_low:
            found = found[found["stock"].fillna(0) <= found["min_stock"].fillna(2)]
        st.caption(f"{len(found)} ürün")
        table(found, BASIC)
        selected = pick_product(find_products(rows, q), "detail_product")
        if selected:
            st.caption(f"SKU: {selected['sku']} | Barkod: {selected['barcode']}")
            st.write(f"**{selected['name']}**")
            st.write(f"Marka: {text(selected.get('brand')) or '—'} · Kategori: {text(selected.get('category')) or '—'}")
            st.write(f"Merkez stok: {selected.get('stock', 0)} · Minimum stok: {selected.get('min_stock', 2)}")
        st.download_button("Tüm ürünleri Excel indir", excel_bytes(df), "koza_urun_listesi.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        st.download_button("Tüm ürünleri CSV indir", df.rename(columns=LABELS).to_csv(index=False).encode("utf-8-sig"),
                           "koza_urun_listesi.csv", "text/csv")

    elif page == "Ürün Yönetimi":
        mode = st.radio("İşlem", ["Mevcut ürünü düzenle", "Yeni ürün ekle"], horizontal=True)
        if mode == "Yeni ürün ekle":
            product_form(sb, rows)
        else:
            q = st.text_input("Ürün adı, barkod veya SKU ara")
            selected = pick_product(find_products(rows, q), "edit_product")
            if selected:
                product_form(sb, rows, selected)

    elif page == "Fiyat Yönetimi":
        q = st.text_input("Ürün adı, barkod veya SKU ara")
        item = pick_product(find_products(rows, q), "price_product")
        if item:
            st.subheader(item["name"])
            st.caption(f"Barkod: {item['barcode']} · SKU: {item['sku']}")
            a, b = st.columns(2)
            a.metric("Merkez stok", int(item.get("stock") or 0))
            b.metric("Alış fiyatı", f"{float(item.get('cost') or 0):.3f} TL")
            st.caption("Boş fiyat tanımsızdır. Bir fiyatı silmek istiyorsan alanı boşaltarak kaydet.")
            with st.form("price_" + item["sku"]):
                values = {k: st.text_input(f"{v} satış fiyatı (TL)", value=format_number(item.get(k)))
                          for k, v in CHANNELS.items()}
                if st.form_submit_button("Fiyatları kaydet"):
                    try:
                        parsed = {k: parse_number(v, k) if v.strip() else None for k, v in values.items()}
                        changed = {k: v for k, v in parsed.items() if item.get(k) != v}
                        if changed:
                            save_change(sb, item, changed, "Satış fiyatları kaydedildi.")
                        else:
                            st.info("Değişiklik yok.")
                    except ValueError as exc:
                        st.error(str(exc))

    elif page == "Stok Yönetimi":
        stock_camera_input()
        barcode = st.text_input("Barkodu okut veya yaz", placeholder="Barkod numarası", key="stock_barcode")
        matches = [r for r in rows if barcode.strip() and normalized_barcode(r["barcode"]) == normalized_barcode(barcode)]
        if not barcode.strip():
            st.info("Barkodu yazabilir veya klavye gibi çalışan barkod okuyucu ile okutabilirsin.")
        elif not matches:
            st.warning("Bu barkod bulunamadı. Ürün Yönetimi bölümünden ekleyebilirsin.")
        else:
            if len(matches) > 1:
                st.warning("Aynı barkoda sahip birden fazla SKU var. Doğru ürünü seç.")
            item = pick_product(matches, "stock_product_" + normalized_barcode(barcode))
            if item:
                current = int(item.get("stock") or 0)
                st.metric("Mevcut merkez stok", current)
                operation = st.radio("İşlem", ["Stok girişi", "Stok çıkışı", "Stok düzeltme"], horizontal=True)
                with st.form("stock_" + item["sku"] + operation, clear_on_submit=True):
                    qty = st.number_input("Yeni stok adedi" if operation == "Stok düzeltme" else "İşlem adedi",
                                          min_value=0 if operation == "Stok düzeltme" else 1,
                                          max_value=INT_MAX, step=1, value=current if operation == "Stok düzeltme" else 1)
                    confirm = st.checkbox("Ürünü ve işlem adedini kontrol ettim.")
                    if st.form_submit_button("Stok işlemini kaydet"):
                        try:
                            if not confirm:
                                raise ValueError("İşlemi onaylayın.")
                            target = int(qty) if operation == "Stok düzeltme" else stock_after(current, int(qty), operation)
                            save_change(sb, item, {"stock": target}, f"Stok güncellendi: {current} → {target} adet.")
                        except ValueError as exc:
                            st.error(str(exc))

    elif page == "Depo Sayımı":
        count_v2_page(sb, rows)

    elif page == "Trendyol":
        trendyol_page(rows)

    elif page == "Excel Aktarımı":
        st.write("Program_Yukleme sayfası bulunan .xlsx dosyasını yükleyin.")
        st.download_button("Mevcut ürünlerin Excel yedeği", excel_bytes(df), "koza_urun_yedegi.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        st.download_button("Boş Excel şablonu", excel_bytes(pd.DataFrame(columns=FIELDS)), "koza_sablon.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        uploaded = st.file_uploader("Excel dosyası seç", type=["xlsx"])
        allow_updates = st.checkbox("Mevcut SKU'ları da güncelle (stok ve fiyat değişebilir)", value=False)
        st.caption("Varsayılan olarak mevcut ürünler atlanır. Güncelleme açılırsa boş hücreler eski değerleri silmez.")
        if uploaded:
            try:
                inserts, updates, errors, skipped = prepare_import(uploaded, rows, allow_updates)
                st.write(f"Yeni: {len(inserts)} · Güncellenecek: {len(updates)} · Atlanan: {skipped}")
                if errors:
                    st.error("Dosyada hatalı satırlar var; hiçbir kayıt yapılmadı.")
                    st.write("\n".join(errors[:30]))
                    if len(errors) > 30:
                        st.caption(f"Toplam {len(errors)} hata.")
                else:
                    preview = inserts + [{"sku": old["sku"], "barcode": old["barcode"],
                                          "name": old["name"], **fields} for old, fields in updates]
                    if preview:
                        st.dataframe(as_frame(preview)[["sku", "barcode", "name", "stock", "cost"]].rename(columns=LABELS),
                                     use_container_width=True, hide_index=True)
                        confirm = st.checkbox("Önizlemeyi kontrol ettim, aktarımı onaylıyorum.")
                        if st.button("Excel aktarımını başlat", disabled=not confirm):
                            try:
                                n, u, conflicts = apply_import(sb, inserts, updates)
                                st.session_state["notice"] = f"Yeni: {n}, güncellenen: {u}, çakışma nedeniyle atlanan: {conflicts}."
                                st.rerun()
                            except Exception:
                                st.error("Aktarım kesildi. Bazı kayıtlar kaydedilmiş olabilir; yeniden yüklemeden önce güncel listeyi kontrol edin.")
                    else:
                        st.info("Aktarılacak yeni kayıt veya değişiklik yok.")
            except Exception:
                st.error("Excel okunamadı. Program_Yukleme sayfasını ve sütun başlıklarını kontrol edin.")


if __name__ == "__main__":
    main()
import io
import uuid
import hashlib
import re
from datetime import datetime, timezone, timedelta
import base64
import json
from urllib.parse import urlencode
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


def now():
    return datetime.now(timezone.utc).isoformat()


@st.cache_resource
def get_supabase():
    return create_client(st.secrets["SUPABASE_URL"], st.secrets["SUPABASE_SECRET_KEY"])


def fetch_rows(sb):
    rows = []
    offset = 0
    while True:
        page = sb.table("products").select("*").is_("merged_into_sku", "null").order("name").order("sku").range(offset, offset + 499).execute().data
        rows.extend(page)
        if len(page) < 500:
            return rows
        offset += 500


def text(value):
    return "" if value is None or pd.isna(value) else str(value).strip()


def parse_number(value, field):
    raw = text(value).replace(",", ".")
    try:
        number = Decimal(raw)
        if not number.is_finite() or number < 0:
            raise ValueError
        if field in ("stock", "min_stock"):
            if number != number.to_integral_value() or number > INT_MAX:
                raise ValueError
            return int(number)
        places = 3 if field == "cost" else 2
        maximum = Decimal("999999999.999") if field == "cost" else (
            Decimal("100") if field == "vat" else Decimal("9999999999.99"))
        if number > maximum or number != number.quantize(Decimal(1).scaleb(-places)):
            raise ValueError
        return float(number)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{LABELS[field]}: geçerli, negatif olmayan sayı girin. Adetler tam sayı olmalı.")


def format_number(value, places=2):
    return "" if value is None or pd.isna(value) else f"{float(value):.{places}f}"


def new_sku(used):
    numbers = [int(m.group(1)) for s in used if (m := re.fullmatch(r"KD-(\d+)", s))]
    i = max(numbers, default=0) + 1
    while f"KD-{i:04d}" in used:
        i += 1
    return f"KD-{i:04d}"


def normalized_barcode(value):
    raw = text(value)
    # Excel bazen tam sayıları .0 ile getirir; baştaki sıfırlar korunur.
    if re.fullmatch(r"\d+\.0+", raw):
        return raw.split(".")[0]
    return raw


def defaults():
    return {"brand": "", "category": "", "variant": "", "description": "",
            "stock": 0, "cost": 0.0, "vat": 20.0, "min_stock": 2,
            **{key: None for key in CHANNELS}}


def as_frame(rows):
    df = pd.DataFrame(rows).reindex(columns=FIELDS)
    for key in ["stock", "cost", "vat", "min_stock", *CHANNELS]:
        df[key] = pd.to_numeric(df[key], errors="coerce")
    return df


def find_products(rows, query):
    query = query.strip().casefold()
    return [r for r in rows if not query or any(query in text(r.get(k)).casefold()
                                                  for k in ("sku", "barcode", "name"))]


def pick_product(rows, key):
    if not rows:
        st.info("Ürün bulunamadı.")
        return None
    by_sku = {r["sku"]: r for r in rows}
    sku = st.selectbox("Ürün seç", list(by_sku), key=key,
                       format_func=lambda x: f"{by_sku[x]['name']} | {by_sku[x]['barcode']} | {x}")
    return by_sku[sku]


def conditional_update(sb, original, fields):
    if not fields:
        return True
    q = sb.table("products").update({**fields, "updated_at": now()}).eq("sku", original["sku"])
    # Aynı ürün başka oturumda güncellenmişse eski değerle üzerine yazma.
    if original.get("updated_at") is None:
        q = q.is_("updated_at", "null")
    else:
        q = q.eq("updated_at", original["updated_at"])
    if "stock" in fields:
        q = q.eq("stock", original.get("stock", 0))
    return bool(q.execute().data)


def save_change(sb, row, fields, message):
    try:
        if not conditional_update(sb, row, fields):
            st.error("Ürün başka bir oturumda değişmiş olabilir. Sayfayı yenileyip tekrar deneyin.")
            return
        st.session_state["notice"] = message
        st.rerun()
    except Exception:
        st.error("İşlem doğrulanamadı. Yeniden işlem yapmadan önce güncel kaydı kontrol edin.")


def stock_after(current, amount, operation):
    if amount < 1:
        raise ValueError("En az 1 adet girin.")
    new = current + amount if operation == "Stok girişi" else current - amount
    if new < 0 or new > INT_MAX:
        raise ValueError("Stok eksiye düşemez ve sayı geçerli aralıkta olmalıdır.")
    return new


def prepare_import(file, rows, allow_updates=False):
    sheet = pd.read_excel(file, sheet_name="Program_Yukleme", dtype=str, keep_default_na=False)
    sheet.columns = [str(c).replace("\xa0", " ").strip() for c in sheet.columns]
    cols = {k: next((c for c in [*aliases, k] if c in sheet.columns), None)
            for k, aliases in ALIASES.items()}
    if not cols["barcode"] or not cols["name"]:
        raise ValueError("Program_Yukleme sayfasında Barkod ve Ürün Adı sütunları gerekli.")
    by_sku = {r["sku"]: r for r in rows}
    by_barcode = {}
    for r in rows:
        by_barcode.setdefault(normalized_barcode(r.get("barcode")), []).append(r)
    used = set(by_sku)
    seen = set()
    seen_unspecified = set()
    inserts, updates, errors = [], [], []
    skipped = 0
    for i, row in sheet.iterrows():
        values = {k: text(row[c]) if c else "" for k, c in cols.items()}
        if not any(values.values()):
            continue
        try:
            barcode = normalized_barcode(values["barcode"])
            name = values["name"]
            if not barcode or not name:
                raise ValueError("Barkod ve ürün adı boş bırakılamaz.")
            sku = values["sku"]
            if sku:
                previous = by_sku.get(sku)
                if previous and normalized_barcode(previous.get("barcode")) != barcode:
                    raise ValueError("Bu SKU farklı barkoda ait. Kayıt değiştirilmedi.")
            else:
                if barcode in seen_unspecified:
                    raise ValueError("Aynı barkod dosyada tekrar ediyor; ayrı SKU belirtin.")
                seen_unspecified.add(barcode)
                matches = by_barcode.get(barcode, [])
                if len(matches) > 1:
                    raise ValueError("Barkod birden fazla üründe var; SKU belirtin.")
                previous = matches[0] if matches else None
                sku = previous["sku"] if previous else new_sku(used)
            if sku in seen:
                raise ValueError("Aynı SKU dosyada tekrar ediyor.")
            seen.add(sku)
            used.add(sku)
            if previous and not allow_updates:
                skipped += 1
                continue
            data = {"sku": sku, "barcode": barcode, "name": name}
            for key, value in values.items():
                if key in ("sku", "barcode", "name") or value == "":
                    continue
                data[key] = parse_number(value, key) if key in (
                    "stock", "cost", "vat", "min_stock", *CHANNELS) else value
            if previous:
                changed = {k: v for k, v in data.items() if k != "sku" and previous.get(k) != v}
                if changed:
                    updates.append((previous, changed))
                else:
                    skipped += 1
            else:
                inserts.append({**defaults(), **data})
        except ValueError as exc:
            errors.append(f"Excel satır {i + 2}: {exc}")
    return inserts, updates, errors, skipped


def apply_import(sb, inserts, updates):
    inserted = updated = conflicted = 0
    for start in range(0, len(inserts), 100):
        batch = [{**r, "updated_at": now()} for r in inserts[start:start+100]]
        # insert, upsert değil: mevcut SKU yanlışlıkla üzerine yazılmaz.
        result = sb.table("products").insert(batch).execute()
        if not result.data or len(result.data) != len(batch):
            raise RuntimeError("Yeni kayıt sayısı doğrulanamadı.")
        inserted += len(batch)
    for previous, fields in updates:
        if conditional_update(sb, previous, fields):
            updated += 1
        else:
            conflicted += 1
    return inserted, updated, conflicted


def excel_bytes(df):
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        df.rename(columns=LABELS).to_excel(writer, sheet_name="Program_Yukleme", index=False)
        ws = writer.sheets["Program_Yukleme"]
        # Barkod ve SKU'ları metin olarak koru, formül olarak yorumlama.
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, str) and cell.data_type == "f":
                    cell.data_type = "s"
        for key in ("sku", "barcode"):
            for col in range(1, len(df.columns) + 1):
                if df.columns[col-1] == key:
                    for cell in ws.iter_cols(min_col=col, max_col=col, min_row=2):
                        for c in cell:
                            c.number_format = "@"
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
    return out.getvalue()


def table(df, fields):
    st.dataframe(df[fields].rename(columns=LABELS), hide_index=True, use_container_width=True,
                 column_config={
                     "Ürün Adı": st.column_config.TextColumn(width="large"),
                     "Barkod": st.column_config.TextColumn(width="medium"),
                     "Merkez Stok": st.column_config.NumberColumn(format="%d"),
                     "Alış Fiyatı": st.column_config.NumberColumn(format="%.3f TL")
                 })


def product_form(sb, rows, original=None):
    editing = original is not None
    item = original or defaults()
    sku = item.get("sku", new_sku({r["sku"] for r in rows}))
    with st.form("edit_" + sku if editing else "new_product"):
        sku_value = st.text_input("İç SKU", value=sku, disabled=editing).strip()
        barcode = st.text_input("Barkod", value=text(item.get("barcode"))).strip()
        name = st.text_input("Ürün adı", value=text(item.get("name"))).strip()
        brand = st.text_input("Marka", value=text(item.get("brand"))).strip()
        category = st.text_input("Kategori", value=text(item.get("category"))).strip()
        variant = st.text_input("Varyant", value=text(item.get("variant"))).strip()
        cost = st.text_input("Alış fiyatı (TL)", value=format_number(item.get("cost"), 3))
        vat = st.text_input("KDV (%)", value=format_number(item.get("vat"), 2))
        minimum = st.number_input("Minimum stok", min_value=0, max_value=INT_MAX,
                                  value=int(item.get("min_stock") or 0), step=1)
        stock = None
        if not editing:
            stock = st.number_input("Başlangıç stoku", min_value=0, max_value=INT_MAX, value=0, step=1)
        desc = st.text_area("Açıklama", value=text(item.get("description")))
        same_barcode = st.checkbox("Aynı barkod başka SKU'da mevcutsa ayrı ürün olarak kaydetmeyi onaylıyorum.")
        submitted = st.form_submit_button("Değişiklikleri kaydet" if editing else "Yeni ürün ekle")
        if not submitted:
            return
        try:
            if not sku_value or not barcode or not name:
                raise ValueError("SKU, barkod ve ürün adı zorunludur.")
            if not editing and any(r["sku"] == sku_value for r in rows):
                raise ValueError("Bu SKU zaten kullanılıyor.")
            if (not editing or barcode != text(item.get("barcode"))) and not same_barcode and any(
                text(r.get("barcode")) == barcode and r["sku"] != sku_value for r in rows
            ):
                raise ValueError("Bu barkod başka SKU'da mevcut. Ayrı ürünse kutuyu onaylayın.")
            data = {"barcode": barcode, "name": name, "brand": brand, "category": category,
                    "variant": variant, "cost": parse_number(cost, "cost"), "vat": parse_number(vat, "vat"),
                    "min_stock": int(minimum), "description": desc}
            if editing:
                changed = {k: v for k, v in data.items() if item.get(k) != v}
                if changed:
                    save_change(sb, item, changed, "Ürün bilgileri kaydedildi.")
                else:
                    st.info("Değişiklik yok.")
            else:
                result = sb.table("products").insert({**defaults(), **data, "sku": sku_value,
                                                       "stock": int(stock), "updated_at": now()}).execute()
                if not result.data:
                    st.error("Kayıt doğrulanamadı. Ürün listesini kontrol edin.")
                    return
                st.session_state["notice"] = "Yeni ürün kaydedildi."
                st.rerun()
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Kayıt yapılamadı veya doğrulanamadı. Ürün listesini kontrol edin.")



# Trendyol V2: yalnızca GET. API anahtarları hiçbir zaman ekrana yazılmaz.
def trendyol_config(store="koza"):
    prefix = "TRENDYOL_ESARE_" if store == "esare" else "TRENDYOL_"
    try:
        seller = str(st.secrets[prefix + "SELLER_ID"]).strip()
        key = str(st.secrets[prefix + "API_KEY"]).strip()
        secret = str(st.secrets[prefix + "API_SECRET"]).strip()
    except Exception:
        raise ValueError(f"Streamlit Secrets bölümünde {prefix}SELLER_ID, {prefix}API_KEY ve {prefix}API_SECRET eksik.")
    if not seller.isdigit() or not key or not secret:
        raise ValueError("Trendyol Satıcı ID veya API bilgileri geçersiz görünüyor.")
    return seller, key, secret


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def trendyol_get(kind, params, store="koza"):
    seller, key, secret = trendyol_config(store)
    paths = {
        "products": f"/integration/product/sellers/{seller}/products/approved",
        "orders": f"/integration/order/sellers/{seller}/v2/orders",
    }
    token = base64.b64encode(f"{key}:{secret}".encode("utf-8")).decode("ascii")
    url = "https://apigw.trendyol.com" + paths[kind] + "?" + urlencode(params)
    req = Request(url, method="GET", headers={
        "Authorization": "Basic " + token,
        "User-Agent": f"{seller} - SelfIntegration",
        "Accept": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            data = json.load(response)
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            raise ValueError("Trendyol beklenen liste biçiminde yanıt vermedi.")
        return data
    except HTTPError as exc:
        code = exc.code
        if code == 401:
            message = "API key, API secret veya Satıcı ID bilgileri kabul edilmedi."
        elif code == 403:
            message = "Trendyol erişim izni vermedi. Entegrasyon yetkilerini kontrol edin."
        elif code == 429:
            message = "İstek sınırı aşıldı. Bir süre bekleyip tekrar deneyin."
        elif code == 400:
            message = "İstek parametreleri kabul edilmedi."
        else:
            message = "Trendyol servisi isteği tamamlayamadı."
        raise ValueError(f"HTTP {code}: {message}") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("Trendyol bağlantısı kurulamadı veya zaman aşımına uğradı.") from None
    except json.JSONDecodeError:
        raise ValueError("Trendyol geçerli JSON yanıtı döndürmedi.") from None


def trendyol_product_rows(data):
    result = []
    for content in data["content"]:
        for variant in content.get("variants") or []:
            stock = variant.get("stock") or {}
            price = variant.get("price") or {}
            result.append({
                "Barkod": text(variant.get("barcode")),
                "Trendyol ürün adı": text(content.get("title")),
                "Trendyol stok": stock.get("quantity"),
                "Trendyol satış fiyatı": price.get("salePrice"),
                "Komisyon (%)": variant.get("commission"),
                "Trendyol stok kodu": text(variant.get("stockCode")),
            })
    return result


def trendyol_order_rows(data):
    # Alıcı adı, adres, telefon, e-posta, kimlik vb. alınan yanıttan
    # ekrana veya oturum belleğine aktarılmaz.
    result = []
    for package in data["content"]:
        for line in package.get("lines") or []:
            result.append({
                "Sipariş no": text(package.get("orderNumber")),
                "Paket durumu": text(package.get("shipmentPackageStatus") or package.get("status")),
                "Barkod": text(line.get("barcode")),
                "Ürün adı": text(line.get("productName")),
                "Adet": line.get("quantity"),
                "Satır durumu": text(line.get("orderLineItemStatusName")),
            })
    return result


def match_trendyol(rows, entries, barcode_field="Barkod"):
    local = {}
    for r in rows:
        local.setdefault(normalized_barcode(r.get("barcode")), []).append(r)
    result = []
    for entry in entries:
        code = normalized_barcode(entry.get(barcode_field))
        candidates = local.get(code, []) if code else []
        match = candidates[0] if len(candidates) == 1 else None
        result.append({
            **entry,
            "Eşleşme": "Eşleşti" if match else ("Birden fazla SKU" if candidates else "Bulunamadı"),
            "İç SKU": match["sku"] if match else "",
            "Merkez stok": match.get("stock") if match else None,
        })
    return result


def trendyol_page(rows):
    st.subheader("Trendyol mağazaları")
    store=st.radio("Mağaza seç", ["koza","esare"], format_func=lambda x:
                  "Koza Dükkan" if x=="koza" else "E Sare Kozmetik",horizontal=True,key="ty_store")
    token="ty_"+store+"_"
    st.caption("Ortak merkez depo; ürün ve sipariş sorguları mağaza bazında ayrıdır.")
    st.info("Sadece okuma modu. Bu bölüm hiçbir siparişi işleme almaz; Trendyol veya merkez stok ve fiyatları değiştirmez.")
    try:
        trendyol_config(store)
        st.caption("Trendyol bağlantı bilgileri tanımlı. Bağlantıyı aşağıdaki butonlarla test edin.")
    except ValueError as exc:
        st.warning(str(exc))
        return

    st.subheader("1. İki ürün ile barkod eşleştirme")
    by_sku = {row["sku"]: row for row in rows}
    options = [sku for sku, row in by_sku.items() if text(row.get("barcode"))]
    selected = st.multiselect(
        "Merkez depodan en fazla iki ürün seç", options,
        max_selections=2,
        format_func=lambda sku: f"{by_sku[sku]['name']} | {by_sku[sku]['barcode']} | {sku}",
        key=token+"test_skus",
    )
    if st.button("Seçili ürünleri Trendyol'da sorgula", disabled=not selected):
        st.session_state.pop(token+"products", None)
        try:
            results = []
            for sku in selected:
                row = by_sku[sku]
                barcode = normalized_barcode(row.get("barcode"))
                data = trendyol_get("products", {"barcode": barcode, "page": 0, "size": 20},store)
                matches = [entry for entry in trendyol_product_rows(data) if normalized_barcode(entry["Barkod"]) == barcode]
                if matches:
                    for match in matches:
                        results.append({**match, "İç SKU": sku, "Merkez stok": row.get("stock"),
                                        "Sonuç": "Barkod eşleşti"})
                else:
                    results.append({"Barkod": barcode, "İç SKU": sku, "Merkez stok": row.get("stock"),
                                    "Sonuç": "Onaylı Trendyol ürünlerinde bulunamadı"})
            st.session_state[token+"products"] = results
            st.success("Ürün API bağlantısı başarılı.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Ürün yanıtı işlenemedi. Hiçbir kayıt değiştirilmedi.")
    if token+"products" in st.session_state:
        st.dataframe(pd.DataFrame(st.session_state[token+"products"]), hide_index=True, use_container_width=True)

    st.subheader("2. Onaylı ürünlerden örnek liste")
    if st.button("İlk 10 Trendyol ürün kaydını getir"):
        st.session_state.pop(token+"sample", None)
        try:
            data = trendyol_get("products", {"page": 0, "size": 10},store)
            st.session_state[token+"sample"] = (data.get("totalElements"), match_trendyol(rows, trendyol_product_rows(data)))
            st.success("Ürün API bağlantısı başarılı.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Ürün yanıtı işlenemedi.")
    if token+"sample" in st.session_state:
        total, sample = st.session_state[token+"sample"]
        if isinstance(total, int):
            st.caption(f"Toplam onaylı ürün kaydı bildirimi: {total}")
        if sample:
            st.dataframe(pd.DataFrame(sample), hide_index=True, use_container_width=True)
        else:
            st.info("İlk sayfada ürün bulunamadı.")

    st.subheader("3. Sipariş bağlantısını test et")
    st.caption("Son 7 günün ilk 20 paketi. Bu bir önizlemedir; eksiksiz sipariş listesi değildir.")
    if st.button("Son 7 günün siparişlerini örnekle"):
        st.session_state.pop(token+"orders", None)
        try:
            end = datetime.now(timezone.utc)
            start = end - timedelta(days=7)
            data = trendyol_get("orders", {
                "startDate": int(start.timestamp() * 1000),
                "endDate": int(end.timestamp() * 1000),
                "page": 0, "size": 20
            },store)
            st.session_state[token+"orders"] = (data.get("totalElements"), len(data["content"]),
                                             match_trendyol(rows, trendyol_order_rows(data)))
            st.success("Sipariş API bağlantısı başarılı.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Sipariş yanıtı işlenemedi.")
    if token+"orders" in st.session_state:
        total, count, orders = st.session_state[token+"orders"]
        st.caption(f"Getirilen paket: {count}" + (f" / Toplam {total}" if isinstance(total, int) else ""))
        if orders:
            st.dataframe(pd.DataFrame(orders), hide_index=True, use_container_width=True)
        else:
            st.info("Sorgulanan sayfada sipariş satırı bulunamadı.")




# Birikimli depo sayımı: gruplar aynı barkodu, partiler ayrı adet ve maliyeti temsil eder.
def group_key(barcode, sku):
    return "B:" + text(barcode) if text(barcode) else "S:" + sku


def count_fetch(sb, table_name, sid):
    result = []
    start = 0
    while True:
        page = sb.table(table_name).select("*").eq("session_id", sid).order(
            "id" if table_name == "koza_count_lots" else ("sku" if table_name == "koza_count_lines" else "group_key")
        ).range(start, start + 499).execute().data
        result.extend(page)
        if len(page) < 500:
            return result
        start += 500


def weighted_lots(lots):
    active = [x for x in lots if x.get("voided_at") is None]
    quantity = sum(int(x["quantity"]) for x in active)
    missing = any(x.get("unit_cost") is None and int(x["quantity"]) > 0 for x in active)
    total = sum((Decimal(str(x["unit_cost"])) * int(x["quantity"])
                 for x in active if x.get("unit_cost") is not None), Decimal(0))
    average = None if not quantity or missing else (total / quantity).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return quantity, average, None if missing else total, missing


def same_stamp(a, b):
    if a is None or b is None:
        return a is None and b is None
    return pd.to_datetime(a, utc=True) == pd.to_datetime(b, utc=True)


def count_v2_report(groups, lines, lots, rows, historical=False):
    products = {r["sku"]: r for r in rows}
    summaries = []
    for g in groups:
        key = g["group_key"]
        members = [l for l in lines if l["group_key"] == key]
        parts = [l for l in lots if l["group_key"] == key]
        qty, avg, total, missing = weighted_lots(parts)
        active = [l for l in parts if l.get("voided_at") is None]
        name = next((l["product_name"] for l in members if l["sku"] == g.get("canonical_sku")),
                    members[0]["product_name"] if members else key)
        stale = any(l["sku"] not in products or
                    group_key(products[l["sku"]].get("barcode"), l["sku"]) != key or
                    l.get("reference_stock") != products[l["sku"]].get("stock") or
                    not same_stamp(l.get("reference_updated_at"), products[l["sku"]].get("updated_at"))
                    for l in members) if g["completed"] and not historical else False
        if missing:
            status = "Alış fiyatı eksik"
        elif not active:
            status = "Sayılmadı"
        elif stale:
            status = "Yeniden doğrula"
        elif g["completed"]:
            status = "Tamamlandı"
        elif len(members) > 1:
            status = "SKU birleştirme onayı"
        else:
            status = "Sayım devam ediyor"
        summaries.append({
            "Grup": key, "Barkod": g.get("barcode") or "", "Ürün adı": name,
            "Merkez stok": sum(int((products.get(l["sku"]) or {}).get("stock") or 0) for l in members) if not historical else
                           sum(int(l.get("reference_stock") or 0) for l in members),
            "Sayılan adet": qty if active else None,
            "Ortalama alış fiyatı": float(avg) if avg is not None else None,
            "Toplam maliyet": float(total) if active and total is not None else None,
            "Kalacak SKU": g.get("canonical_sku") or "",
            "SKU sayısı": len(members), "Durum": status,
        })
    return summaries


def count_import_preview(file_bytes, sheet, groups, default_area):
    raw = pd.read_excel(io.BytesIO(file_bytes), sheet_name=sheet, dtype=str, keep_default_na=False)
    raw.columns = [str(c).replace("\xa0"," ").strip() for c in raw.columns]
    aliases = {"barcode": ["Barkod","Orijinal Barkod / GTIN","barcode","GTIN"],
               "quantity": ["Sayım Adedi","Sayılan Adet","Fiziksel Sayım","Adet","Stok","Merkez Stok","Depo Stoğu"],
               "cost": ["Alış Fiyatı","Birim Alış Fiyatı","Alış Fiyatı (TL)","Ürünün alış fiyatı","cost"],
               "area": ["Depo Bölümü","Bölüm","Raf","Alan"]}
    cols = {k: next((a for a in names if a in raw.columns), None) for k,names in aliases.items()}
    if not all(cols[k] for k in ("barcode","quantity","cost")):
        raise ValueError("Barkod, Sayım Adedi (veya Stok) ve Alış Fiyatı sütunları gerekli.")
    index = {text(g["barcode"]): g["group_key"] for g in groups if text(g.get("barcode"))}
    records, errors = [], []
    digest = hashlib.sha256(file_bytes).hexdigest()
    for i,row in raw.iterrows():
        if not any(text(row[c]) for c in cols.values() if c):
            continue
        try:
            code = normalized_barcode(row[cols["barcode"]])
            if code not in index:
                raise ValueError(f"Barkod sayıma dahil değil: {code}. Önce ürün kaydını ekle.")
            qty = parse_number(row[cols["quantity"]],"stock")
            v = text(row[cols["cost"]])
            if not v and qty>0:
                raise ValueError("Pozitif adet için alış fiyatı zorunlu.")
            cost = parse_number(v,"cost") if v else 0
            area = text(row[cols["area"]]) if cols["area"] else ""
            area = area or default_area.strip()
            if not area or len(area)>200:
                raise ValueError("Depo bölümü gerekli.")
            records.append({"group_key":index[code], "quantity":qty, "unit_cost":cost, "area":area,
                            "entry_key":f"excel:{digest}:{sheet}:{i+2}"[:150]})
        except ValueError as e:
            errors.append(f"Satır {i+2}: {e}")
    if len(records)>5000:
        errors.append("Bir dosyada en fazla 5000 sayım satırı aktarılabilir.")
    return records,errors


def count_v2_page(sb, rows):
    st.subheader("Birikimli Depo Sayımı")
    st.info("Aynı barkodun farklı raflarda bulunan adetleri ve alış fiyatları ayrı kaydedilir. Toplam adet ve ağırlıklı alış fiyatı hesaplanır. Merkez stok ve maliyet yalnızca son onayda değişir; Trendyol'a veri gönderilmez.")
    st.warning("Fiziksel giriş ve çıkışlar sayımı değiştirebilir. Sayılmış ürün hareket görürse ilgili sayım satırlarını düzelt; son onaydan önce depoyu kontrol et.")
    try:
        active = sb.table("koza_count_sessions").select("*").eq("status","open").limit(1).execute().data
        session = active[0] if active else None
    except Exception:
        st.error("Sayım tablolarına erişilemedi. Birikimli sayım SQL kurulumunu kontrol edin.")
        return
    if not session:
        try:
            previous = sb.table("koza_count_sessions").select("*").eq("status","applied").order("applied_at",desc=True).limit(1).execute().data
            if previous:
                pid = previous[0]["id"]
                old_groups = count_fetch(sb,"koza_count_groups",pid)
                if old_groups:
                    history = count_v2_report(old_groups,count_fetch(sb,"koza_count_lines",pid),count_fetch(sb,"koza_count_lots",pid),[],True)
                    st.download_button("Son tamamlanan sayım raporu",pd.DataFrame(history).to_csv(index=False).encode("utf-8-sig"),
                                       "koza_tamamlanan_sayim.csv","text/csv")
        except Exception:
            st.caption("Önceki sayım raporu getirilemedi.")
        if st.button("Birikimli depo sayımını başlat",disabled=not rows):
            try:
                sb.rpc("koza_count_v2_start").execute()
                st.rerun()
            except Exception:
                st.error("Sayım başlatılamadı. SQL kurulumunu ve bağlantıyı kontrol edin.")
        return

    sid = session["id"]
    try:
        groups = count_fetch(sb,"koza_count_groups",sid)
        lines = count_fetch(sb,"koza_count_lines",sid)
        lots = count_fetch(sb,"koza_count_lots",sid)
    except Exception:
        st.error("Birikimli sayım tabloları bulunamadı veya okunamadı.")
        return
    if not groups:
        st.write("Açık önceki sayım bulundu. Önceki adetler korunarak birikimli sisteme aktarılacak.")
        if st.button("Mevcut sayımı birikimli sisteme geçir"):
            try:
                sb.rpc("koza_count_v2_start").execute()
                st.rerun()
            except Exception:
                st.error("Geçiş tamamlanamadı. SQL kurulumunu kontrol edin.")
        return

    report = count_v2_report(groups,lines,lots,rows)
    products = {r["sku"]:r for r in rows}
    line_skus = {l["sku"] for l in lines}
    extra = set(products)-line_skus
    missing = line_skus-set(products)
    done = sum(r["Durum"]=="Tamamlandı" for r in report)
    a,b,c = st.columns(3)
    a.metric("Ürün / barkod grubu", len(groups))
    b.metric("Tamamlandı", f"{done}/{len(groups)}")
    c.metric("Sayılan toplam adet",sum(r["Sayılan adet"] or 0 for r in report))
    st.progress(done/len(groups) if groups else 0.0)
    if extra:
        st.warning(f"{len(extra)} yeni SKU sayıma henüz dahil değil.")
        if st.button("Yeni ürünleri sayıma ekle"):
            try:
                sb.rpc("koza_count_v2_start").execute()
                st.rerun()
            except Exception:
                st.error("Yeni ürünler eklenemedi.")
    if missing:
        st.error("Merkezde artık bulunmayan SKU var; nihai onay engellendi.")

    tabs=st.tabs(["Barkodla sayım", "Excel sayımı aktar", "Sayım raporu"])
    by_group={g["group_key"]:g for g in groups}
    by_report={r["Grup"]:r for r in report}
    with tabs[0]:
        q=st.text_input("Barkodu okut veya ürün adını yaz",key="v2_count_query").strip()
        choices=[r for r in report if q and (q.casefold() in r["Ürün adı"].casefold() or q==text(r["Barkod"]) or
                 any(q.casefold() in l["sku"].casefold() for l in lines if l["group_key"]==r["Grup"]))]
        if q and not choices:
            st.warning("Ürün sayıma dahil değil. Ürün Yönetimi'nden ekleyip yeni ürünleri sayıma ekleyin.")
        if choices:
            key=st.selectbox("Ürün",[r["Grup"] for r in choices],format_func=lambda k:
                f"{by_report[k]['Ürün adı']} | {by_report[k]['Barkod']}",key="v2_count_select")
            g=by_group[key]; info=by_report[key]
            group_lots=[t for t in lots if t["group_key"]==key]
            live=[t for t in group_lots if t.get("voided_at") is None]
            qty,avg,total,cost_missing=weighted_lots(group_lots)
            st.write(f"**{info['Ürün adı']}**")
            st.caption(f"Barkod: {info['Barkod']} · {info['Durum']}")
            a,b=st.columns(2)
            a.metric("Birikimli sayım",qty)
            b.metric("Ortalama alış fiyatı",f"{avg:.3f} TL" if avg is not None else "—")
            if cost_missing:
                st.warning("Önceki sayımda maliyeti bilinmeyen satır var. Aşağıdan birim fiyatı gir.")
            with st.form("lot_"+key,clear_on_submit=True):
                area=st.text_input("Depo bölümü / raf",placeholder="Örn. Arka depo, raf 2")
                amount=st.number_input("Bu bölümde bulunan adet (yoksa 0)",min_value=0,max_value=INT_MAX,value=None,step=1)
                cost=st.text_input("Bu partinin birim alış fiyatı (TL)",placeholder="Örn. 110,028")
                confirmed=st.checkbox("Bu adedi daha önce girmedim.")
                if st.form_submit_button("Sayıma ekle"):
                    try:
                        if amount is None or not area.strip() or not confirmed:
                            raise ValueError("Bölüm, adet ve onay zorunlu.")
                        cents=parse_number(cost,"cost") if cost.strip() else (0 if amount==0 else None)
                        if cents is None:
                            raise ValueError("Alış fiyatını girin.")
                        sb.rpc("koza_count_v2_add",{"p_session":sid,"p_group":key,"p_quantity":int(amount),
                           "p_cost":cents,"p_area":area.strip(),"p_key":"manual:"+str(uuid.uuid4())}).execute()
                        st.session_state["notice"]="Sayım partisi eklendi. Merkez stok değişmedi."
                        st.rerun()
                    except ValueError as e:
                        st.error(str(e))
                    except Exception:
                        st.error("Parti doğrulanamadı. Tekrar girmeden önce sayım geçmişini kontrol edin.")
            if group_lots:
                st.caption("Sayım geçmişi — iptal edilen kayıtlar toplamda yer almaz.")
                st.dataframe(pd.DataFrame([{"Bölüm":t["area"],"Adet":t["quantity"],"Birim alış fiyatı":t["unit_cost"],
                    "Durum":"İptal" if t.get("voided_at") else "Aktif"} for t in group_lots]),hide_index=True,use_container_width=True)
            if live:
                chosen=st.selectbox("Düzeltilecek sayım satırı",[t["id"] for t in live],
                    format_func=lambda i:next(f"{t['area']} | {t['quantity']} adet | {t.get('unit_cost')} TL" for t in live if t["id"]==i),
                    key="fix_"+key)
                with st.form("fix_form_"+key):
                    action=st.radio("İşlem",["Alış fiyatını düzelt","Yanlış satırı iptal et"],horizontal=True)
                    corrected=st.text_input("Yeni birim alış fiyatı (TL)")
                    chk=st.checkbox("Seçilen kayıt üzerinde bu işlemi onaylıyorum.")
                    if st.form_submit_button("Düzeltmeyi uygula"):
                        if not chk:
                            st.error("Önce onay kutusunu işaretle.")
                        else:
                            try:
                                if action=="Alış fiyatını düzelt":
                                    sb.rpc("koza_count_v2_cost",{"p_session":sid,"p_lot":chosen,
                                         "p_cost":parse_number(corrected,"cost")}).execute()
                                else:
                                    sb.rpc("koza_count_v2_void",{"p_session":sid,"p_lot":chosen}).execute()
                                st.rerun()
                            except ValueError as e:
                                st.error(str(e))
                            except Exception:
                                st.error("Düzeltme doğrulanamadı. Sayım geçmişine bak.")
            members=[l for l in lines if l["group_key"]==key]
            if members:
                choices_sku=[l["sku"] for l in members]
                st.subheader("Bu barkodu tamamla")
                if len(members)>1:
                    st.warning("Bu barkodun birden çok SKU'su var. Son onayda seçtiğin ana SKU kalır; diğer kayıtlar silinmez, arşivlenir ve aktif stokları sıfırlanır. Satış fiyatları korunur.")
                    st.dataframe(pd.DataFrame([{"SKU":l["sku"],"Ürün":l["product_name"],
                        "Merkez stok":products.get(l["sku"],{}).get("stock"),"Alış fiyatı":products.get(l["sku"],{}).get("cost")}
                        for l in members]),hide_index=True)
                with st.form("complete_"+key):
                    canonical=st.selectbox("Kalacak ana SKU",choices_sku,
                        index=choices_sku.index(g["canonical_sku"]) if g.get("canonical_sku") in choices_sku else 0)
                    verify=st.checkbox("Bu barkodun tüm depo bölümlerini saydım. Ana SKU seçimini de onaylıyorum.")
                    if st.form_submit_button("Bu barkodu tamamlandı işaretle",disabled=not live or cost_missing):
                        if not verify:
                            st.error("Tüm bölgeleri saydığını ve SKU seçimini onayla.")
                        else:
                            try:
                                sb.rpc("koza_count_v2_complete",{"p_session":sid,"p_group":key,"p_canonical":canonical}).execute()
                                st.rerun()
                            except Exception:
                                st.error("Tamamlama başarısız. Ürün listesini ve sayım satırlarını kontrol edin.")

    with tabs[1]:
        st.write("Önceden saydığın Excel'i aktar: Barkod, Sayım Adedi (veya Stok), Alış Fiyatı ve isteğe bağlı Depo Bölümü.")
        st.warning("Her satır ayrı fiziksel sayım partisi kabul edilir. Aynı barkod tekrarlanabilir; adetler toplanır. Aynı dosya tekrar yüklenirse satırları tekrar sayılmaz. Farklı kopya veya değiştirilmiş dosyada aynı fiziksel sayımı tekrar yükleme.")
        template=pd.DataFrame(columns=["Barkod","Sayım Adedi","Alış Fiyatı","Depo Bölümü"])
        buf=io.BytesIO()
        with pd.ExcelWriter(buf,engine="openpyxl") as w:
            template.to_excel(w,sheet_name="Sayim",index=False)
        st.download_button("Sayım Excel şablonunu indir",buf.getvalue(),"koza_sayim_sablonu.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        file=st.file_uploader("Fiziksel depo sayım Excel dosyası",type=["xlsx"],key="count_excel_file")
        default_area=st.text_input("Dosyada bölüm yoksa depo bölümü",placeholder="Örn. Ön depo")
        if file:
            try:
                contents=file.getvalue()
                names=pd.ExcelFile(io.BytesIO(contents)).sheet_names
                sheet=st.selectbox("Excel sayfası",names)
                items,errors=count_import_preview(contents,sheet,groups,default_area)
                existing={t["entry_key"] for t in lots}
                pending=[t for t in items if t["entry_key"] not in existing]
                st.write(f"Yeni parti: {len(pending)} · Daha önce kaydedilmiş: {len(items)-len(pending)} · Hata: {len(errors)}")
                if errors:
                    st.error("Hatalı satırlar var. Aktarım yapılmayacak.")
                    st.write("\n".join(errors[:30]))
                elif pending:
                    preview=[{**t,"Barkod":by_group[t["group_key"]]["barcode"]} for t in pending]
                    st.dataframe(pd.DataFrame(preview)[["Barkod","quantity","unit_cost","area"]].rename(columns={
                      "quantity":"Adet","unit_cost":"Birim alış fiyatı","area":"Depo bölümü"}),hide_index=True)
                    confirm=st.checkbox("Bu fiziksel sayımın daha önce girilmediğini kontrol ettim.")
                    if st.button("Bu sayım satırlarını ekle",disabled=not confirm):
                        try:
                            result=sb.rpc("koza_count_v2_import",{"p_session":sid,"p_lots":pending}).execute()
                            st.session_state["notice"]=f"{result.data} sayım partisi eklendi."
                            st.rerun()
                        except Exception:
                            st.error("Aktarım doğrulanamadı. Tekrar yüklemeden önce sayım raporunu kontrol edin.")
            except Exception:
                st.error("Excel okunamadı. Sütunları ve dosya biçimini kontrol edin.")

    with tabs[2]:
        filter_status=st.selectbox("Durum",["Tümü","Sayılmadı","Sayım devam ediyor","Alış fiyatı eksik","SKU birleştirme onayı","Yeniden doğrula","Tamamlandı"])
        shown=[r for r in report if filter_status=="Tümü" or r["Durum"]==filter_status]
        st.dataframe(pd.DataFrame(shown).drop(columns=["Grup"],errors="ignore"),hide_index=True,use_container_width=True)
        st.download_button("Barkod bazında sayım raporu indir",pd.DataFrame(report).drop(columns=["Grup"]).to_csv(index=False).encode("utf-8-sig"),
                           "koza_birikimli_sayim.csv","text/csv")
        lot_report=[{"Barkod":by_group[t["group_key"]].get("barcode"),"Bölüm":t["area"],"Adet":t["quantity"],
            "Alış fiyatı":t["unit_cost"],"İptal":bool(t.get("voided_at")),"Kayıt tarihi":t["created_at"]} for t in lots]
        st.download_button("Parti geçmişi indir",pd.DataFrame(lot_report).to_csv(index=False).encode("utf-8-sig"),
                           "koza_sayim_partileri.csv","text/csv")
        st.warning("Sadece bütün depo bölümleri gerçekten sayıldıysa tek SKU'lu ve fiyatı eksiksiz grupları topluca tamamlandı olarak işaretle. Çift SKU'lu gruplar ayrı onay ister.")
        if st.checkbox("Tek SKU'lu girilmiş sayımların tüm bölümlerini kontrol ettim."):
            if st.button("Uygun tek SKU'lu sayımları tamamlandı işaretle"):
                try:
                    sb.rpc("koza_count_v2_complete_unique",{"p_session":sid}).execute()
                    st.rerun()
                except Exception:
                    st.error("Toplu tamamlama başarısız. Ürün listesini tekrar kontrol edin.")

    st.subheader("Nihai sayım onayı")
    ready=bool(report) and done==len(report) and not extra and not missing
    if not ready:
        st.info("Tüm barkodlar tamamlanmadan merkez stok ve alış fiyatı değiştirilemez.")
        return
    totalqty=sum(r["Sayılan adet"] or 0 for r in report)
    costtotal=sum(r["Toplam maliyet"] or 0 for r in report)
    merged=sum(r["SKU sayısı"]-1 for r in report)
    st.write(f"Yeni toplam stok: {totalqty} adet · Toplam sayım maliyeti: {costtotal:,.2f} TL · Arşivlenecek mükerrer SKU: {merged}")
    st.warning("Bu işlem merkez stokları ve ağırlıklı alış fiyatlarını günceller. Mükerrer SKU'lar arşivlenir, satış fiyatları korunur. Sıfır adetli ürünün eski alış fiyatı korunur. Trendyol'a veri gönderilmez.")
    with st.form("final_v2_"+sid):
        chk=st.checkbox("Tüm depo alanlarının sayıldığını, hareketlerin kontrol edildiğini ve varsa ana SKU seçimlerini onaylıyorum.")
        phrase=st.text_input("Onay için SAYIMI ONAYLIYORUM yaz")
        if st.form_submit_button("Merkez stok ve alış fiyatlarını uygula"):
            if not chk or phrase.strip()!="SAYIMI ONAYLIYORUM":
                st.error("İki onay koşulu da gerekli.")
            else:
                try:
                    result=sb.rpc("koza_count_v2_apply",{"p_session":sid}).execute()
                    st.session_state["notice"]="Sayım onaylandı. Merkez stok ve alış maliyeti güncellendi; Trendyol değişmedi."
                    st.rerun()
                except Exception:
                    st.error("Sayım uygulanamadı veya sonuç doğrulanamadı. Değişen kayıtları kontrol edin; SQL eksik/stok değişen sayımın uygulanmasını engeller.")


def main():
    try:
        sb = get_supabase()
        rows = fetch_rows(sb)
        df = as_frame(rows)
    except Exception:
        st.error("Veritabanına bağlanılamadı. Secrets ve bağlantı ayarlarını kontrol edin.")
        st.stop()

    st.title("📦 Koza Dükkan")
    st.caption("Stok ve ürün yönetimi · 10 pazaryeri · 11 satış kanalı")
    st.info("Pazaryeri API bağlantıları henüz kurulmadı. Buradaki değişiklikler yalnızca merkezi veritabanına kaydedilir.")
    if "notice" in st.session_state:
        st.success(st.session_state.pop("notice"))
    page = st.radio("Menü", ["Genel Bakış", "Ürünler", "Ürün Yönetimi", "Fiyat Yönetimi",
                            "Stok Yönetimi", "Excel Aktarımı", "Depo Sayımı", "Trendyol"], horizontal=True, label_visibility="collapsed")
    low = df[df["stock"].fillna(0) <= df["min_stock"].fillna(2)]

    if page == "Genel Bakış":
        a, b, c = st.columns(3)
        a.metric("Ürün sayısı", len(rows))
        b.metric("Toplam merkez stok", int(df["stock"].fillna(0).sum()))
        c.metric("Minimum stok seviyesinde", len(low))
        st.subheader("Kritik stok uyarıları")
        if low.empty:
            st.success("Kritik stokta ürün bulunmuyor.")
        else:
            table(low, ["name", "barcode", "stock", "min_stock"])

    elif page == "Ürünler":
        q = st.text_input("Ürün adı, barkod veya SKU ara")
        only_low = st.checkbox("Sadece kritik stoktaki ürünler")
        found = as_frame(find_products(rows, q))
        if only_low:
            found = found[found["stock"].fillna(0) <= found["min_stock"].fillna(2)]
        st.caption(f"{len(found)} ürün")
        table(found, BASIC)
        selected = pick_product(find_products(rows, q), "detail_product")
        if selected:
            st.caption(f"SKU: {selected['sku']} | Barkod: {selected['barcode']}")
            st.write(f"**{selected['name']}**")
            st.write(f"Marka: {text(selected.get('brand')) or '—'} · Kategori: {text(selected.get('category')) or '—'}")
            st.write(f"Merkez stok: {selected.get('stock', 0)} · Minimum stok: {selected.get('min_stock', 2)}")
        st.download_button("Tüm ürünleri Excel indir", excel_bytes(df), "koza_urun_listesi.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        st.download_button("Tüm ürünleri CSV indir", df.rename(columns=LABELS).to_csv(index=False).encode("utf-8-sig"),
                           "koza_urun_listesi.csv", "text/csv")

    elif page == "Ürün Yönetimi":
        mode = st.radio("İşlem", ["Mevcut ürünü düzenle", "Yeni ürün ekle"], horizontal=True)
        if mode == "Yeni ürün ekle":
            product_form(sb, rows)
        else:
            q = st.text_input("Ürün adı, barkod veya SKU ara")
            selected = pick_product(find_products(rows, q), "edit_product")
            if selected:
                product_form(sb, rows, selected)

    elif page == "Fiyat Yönetimi":
        q = st.text_input("Ürün adı, barkod veya SKU ara")
        item = pick_product(find_products(rows, q), "price_product")
        if item:
            st.subheader(item["name"])
            st.caption(f"Barkod: {item['barcode']} · SKU: {item['sku']}")
            a, b = st.columns(2)
            a.metric("Merkez stok", int(item.get("stock") or 0))
            b.metric("Alış fiyatı", f"{float(item.get('cost') or 0):.3f} TL")
            st.caption("Boş fiyat tanımsızdır. Bir fiyatı silmek istiyorsan alanı boşaltarak kaydet.")
            with st.form("price_" + item["sku"]):
                values = {k: st.text_input(f"{v} satış fiyatı (TL)", value=format_number(item.get(k)))
                          for k, v in CHANNELS.items()}
                if st.form_submit_button("Fiyatları kaydet"):
                    try:
                        parsed = {k: parse_number(v, k) if v.strip() else None for k, v in values.items()}
                        changed = {k: v for k, v in parsed.items() if item.get(k) != v}
                        if changed:
                            save_change(sb, item, changed, "Satış fiyatları kaydedildi.")
                        else:
                            st.info("Değişiklik yok.")
                    except ValueError as exc:
                        st.error(str(exc))

    elif page == "Stok Yönetimi":
        barcode = st.text_input("Barkodu okut veya yaz", placeholder="Barkod numarası")
        matches = [r for r in rows if barcode.strip() and normalized_barcode(r["barcode"]) == normalized_barcode(barcode)]
        if not barcode.strip():
            st.info("Barkodu yazabilir veya klavye gibi çalışan barkod okuyucu ile okutabilirsin.")
        elif not matches:
            st.warning("Bu barkod bulunamadı. Ürün Yönetimi bölümünden ekleyebilirsin.")
        else:
            if len(matches) > 1:
                st.warning("Aynı barkoda sahip birden fazla SKU var. Doğru ürünü seç.")
            item = pick_product(matches, "stock_product_" + normalized_barcode(barcode))
            if item:
                current = int(item.get("stock") or 0)
                st.metric("Mevcut merkez stok", current)
                operation = st.radio("İşlem", ["Stok girişi", "Stok çıkışı", "Stok düzeltme"], horizontal=True)
                with st.form("stock_" + item["sku"] + operation, clear_on_submit=True):
                    qty = st.number_input("Yeni stok adedi" if operation == "Stok düzeltme" else "İşlem adedi",
                                          min_value=0 if operation == "Stok düzeltme" else 1,
                                          max_value=INT_MAX, step=1, value=current if operation == "Stok düzeltme" else 1)
                    confirm = st.checkbox("Ürünü ve işlem adedini kontrol ettim.")
                    if st.form_submit_button("Stok işlemini kaydet"):
                        try:
                            if not confirm:
                                raise ValueError("İşlemi onaylayın.")
                            target = int(qty) if operation == "Stok düzeltme" else stock_after(current, int(qty), operation)
                            save_change(sb, item, {"stock": target}, f"Stok güncellendi: {current} → {target} adet.")
                        except ValueError as exc:
                            st.error(str(exc))

    elif page == "Depo Sayımı":
        count_v2_page(sb, rows)

    elif page == "Trendyol":
        trendyol_page(rows)

    elif page == "Excel Aktarımı":
        st.write("Program_Yukleme sayfası bulunan .xlsx dosyasını yükleyin.")
        st.download_button("Mevcut ürünlerin Excel yedeği", excel_bytes(df), "koza_urun_yedegi.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        st.download_button("Boş Excel şablonu", excel_bytes(pd.DataFrame(columns=FIELDS)), "koza_sablon.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        uploaded = st.file_uploader("Excel dosyası seç", type=["xlsx"])
        allow_updates = st.checkbox("Mevcut SKU'ları da güncelle (stok ve fiyat değişebilir)", value=False)
        st.caption("Varsayılan olarak mevcut ürünler atlanır. Güncelleme açılırsa boş hücreler eski değerleri silmez.")
        if uploaded:
            try:
                inserts, updates, errors, skipped = prepare_import(uploaded, rows, allow_updates)
                st.write(f"Yeni: {len(inserts)} · Güncellenecek: {len(updates)} · Atlanan: {skipped}")
                if errors:
                    st.error("Dosyada hatalı satırlar var; hiçbir kayıt yapılmadı.")
                    st.write("\n".join(errors[:30]))
                    if len(errors) > 30:
                        st.caption(f"Toplam {len(errors)} hata.")
                else:
                    preview = inserts + [{"sku": old["sku"], "barcode": old["barcode"],
                                          "name": old["name"], **fields} for old, fields in updates]
                    if preview:
                        st.dataframe(as_frame(preview)[["sku", "barcode", "name", "stock", "cost"]].rename(columns=LABELS),
                                     use_container_width=True, hide_index=True)
                        confirm = st.checkbox("Önizlemeyi kontrol ettim, aktarımı onaylıyorum.")
                        if st.button("Excel aktarımını başlat", disabled=not confirm):
                            try:
                                n, u, conflicts = apply_import(sb, inserts, updates)
                                st.session_state["notice"] = f"Yeni: {n}, güncellenen: {u}, çakışma nedeniyle atlanan: {conflicts}."
                                st.rerun()
                            except Exception:
                                st.error("Aktarım kesildi. Bazı kayıtlar kaydedilmiş olabilir; yeniden yüklemeden önce güncel listeyi kontrol edin.")
                    else:
                        st.info("Aktarılacak yeni kayıt veya değişiklik yok.")
            except Exception:
                st.error("Excel okunamadı. Program_Yukleme sayfasını ve sütun başlıklarını kontrol edin.")


if __name__ == "__main__":
    main()
