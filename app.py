import io
import re
from datetime import datetime, timezone, timedelta
import base64
import json
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from decimal import Decimal, InvalidOperation

import pandas as pd
import streamlit as st
from supabase import create_client

st.set_page_config(page_title="Koza Dükkan Stok Paneli", page_icon="📦", layout="wide")

CHANNELS = {
    "trendyol": "Trendyol", "hepsiburada": "Hepsiburada", "n11": "N11",
    "amazon": "Amazon", "pttavm": "PTT AVM", "pazarama": "Pazarama",
    "ecza1": "Ecza1", "farmazon": "Farmazon", "ciceksepeti": "ÇiçekSepeti",
    "shopier": "Shopier"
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
        page = sb.table("products").select("*").order("name").order("sku").range(offset, offset + 499).execute().data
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
def trendyol_config():
    try:
        seller = str(st.secrets["TRENDYOL_SELLER_ID"]).strip()
        key = str(st.secrets["TRENDYOL_API_KEY"]).strip()
        secret = str(st.secrets["TRENDYOL_API_SECRET"]).strip()
    except Exception:
        raise ValueError("Streamlit Secrets bölümünde TRENDYOL_SELLER_ID, TRENDYOL_API_KEY ve TRENDYOL_API_SECRET eksik.")
    if not seller.isdigit() or not key or not secret:
        raise ValueError("Trendyol Satıcı ID veya API bilgileri geçersiz görünüyor.")
    return seller, key, secret


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def trendyol_get(kind, params):
    seller, key, secret = trendyol_config()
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
    st.subheader("Trendyol bağlantı testi")
    st.info("Sadece okuma modu. Bu bölüm hiçbir siparişi işleme almaz; Trendyol veya merkez stok ve fiyatları değiştirmez.")
    try:
        trendyol_config()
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
        key="ty_test_skus",
    )
    if st.button("Seçili ürünleri Trendyol'da sorgula", disabled=not selected):
        st.session_state.pop("ty_products", None)
        try:
            results = []
            for sku in selected:
                row = by_sku[sku]
                barcode = normalized_barcode(row.get("barcode"))
                data = trendyol_get("products", {"barcode": barcode, "page": 0, "size": 20})
                matches = [entry for entry in trendyol_product_rows(data) if normalized_barcode(entry["Barkod"]) == barcode]
                if matches:
                    for match in matches:
                        results.append({**match, "İç SKU": sku, "Merkez stok": row.get("stock"),
                                        "Sonuç": "Barkod eşleşti"})
                else:
                    results.append({"Barkod": barcode, "İç SKU": sku, "Merkez stok": row.get("stock"),
                                    "Sonuç": "Onaylı Trendyol ürünlerinde bulunamadı"})
            st.session_state["ty_products"] = results
            st.success("Ürün API bağlantısı başarılı.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Ürün yanıtı işlenemedi. Hiçbir kayıt değiştirilmedi.")
    if "ty_products" in st.session_state:
        st.dataframe(pd.DataFrame(st.session_state["ty_products"]), hide_index=True, use_container_width=True)

    st.subheader("2. Onaylı ürünlerden örnek liste")
    if st.button("İlk 10 Trendyol ürün kaydını getir"):
        st.session_state.pop("ty_sample", None)
        try:
            data = trendyol_get("products", {"page": 0, "size": 10})
            st.session_state["ty_sample"] = (data.get("totalElements"), match_trendyol(rows, trendyol_product_rows(data)))
            st.success("Ürün API bağlantısı başarılı.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Ürün yanıtı işlenemedi.")
    if "ty_sample" in st.session_state:
        total, sample = st.session_state["ty_sample"]
        if isinstance(total, int):
            st.caption(f"Toplam onaylı ürün kaydı bildirimi: {total}")
        if sample:
            st.dataframe(pd.DataFrame(sample), hide_index=True, use_container_width=True)
        else:
            st.info("İlk sayfada ürün bulunamadı.")

    st.subheader("3. Sipariş bağlantısını test et")
    st.caption("Son 7 günün ilk 20 paketi. Bu bir önizlemedir; eksiksiz sipariş listesi değildir.")
    if st.button("Son 7 günün siparişlerini örnekle"):
        st.session_state.pop("ty_orders", None)
        try:
            end = datetime.now(timezone.utc)
            start = end - timedelta(days=7)
            data = trendyol_get("orders", {
                "startDate": int(start.timestamp() * 1000),
                "endDate": int(end.timestamp() * 1000),
                "page": 0, "size": 20
            })
            st.session_state["ty_orders"] = (data.get("totalElements"), len(data["content"]),
                                             match_trendyol(rows, trendyol_order_rows(data)))
            st.success("Sipariş API bağlantısı başarılı.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Sipariş yanıtı işlenemedi.")
    if "ty_orders" in st.session_state:
        total, count, orders = st.session_state["ty_orders"]
        st.caption(f"Getirilen paket: {count}" + (f" / Toplam {total}" if isinstance(total, int) else ""))
        if orders:
            st.dataframe(pd.DataFrame(orders), hide_index=True, use_container_width=True)
        else:
            st.info("Sorgulanan sayfada sipariş satırı bulunamadı.")



# Depo sayımı: fiziksel adetler ayrı tablolarda saklanır; yalnızca
# açık ve eksiksiz sayım, açık onaydan sonra merkez stoğa uygulanır.
def count_fetch_lines(sb, session_id):
    result = []
    offset = 0
    while True:
        page = sb.table("koza_count_lines").select("*").eq(
            "session_id", session_id).order("sku").range(offset, offset + 499).execute().data
        result.extend(page)
        if len(page) < 500:
            return result
        offset += 500


def count_same_timestamp(a, b):
    if a is None or b is None:
        return a is None and b is None
    return pd.to_datetime(a, utc=True) == pd.to_datetime(b, utc=True)


def count_status(line, current):
    if current is None:
        return "Ürün kaydı yok"
    if line.get("counted_quantity") is None:
        return "Sayılmadı"
    if (line.get("reference_stock") != current.get("stock")
        or not count_same_timestamp(line.get("reference_updated_at"), current.get("updated_at"))):
        return "Yeniden sayılacak"
    return "Sayıldı"


def count_report(lines, rows):
    products = {r["sku"]: r for r in rows}
    report = []
    for line in lines:
        current = products.get(line["sku"])
        status = count_status(line, current)
        qty = line.get("counted_quantity")
        center = current.get("stock") if current is not None else None
        report.append({
            "SKU": line["sku"],
            "Barkod": text((current or line).get("barcode")),
            "Ürün adı": (current or line).get("name") or line["product_name"],
            "Merkez stok": center,
            "Fiziksel sayım": qty,
            "Fark": qty - center if qty is not None and center is not None else None,
            "Durum": status,
        })
    return report


def count_csv(report):
    return pd.DataFrame(report).to_csv(index=False).encode("utf-8-sig")


def count_page(sb, rows):
    st.subheader("Depo Sayımı")
    st.info("Sayım sonuçları ayrı kaydedilir. Merkez stoklar, sen tüm sayımı açıkça onaylayana kadar değişmez. Trendyol'a hiçbir veri gönderilmez.")
    st.warning("Sayım sırasında depoya ürün girişi veya çıkışı olursa kaydını tut. Sayılmış bir ürün hareket gördüyse onu yeniden say. Son onaydan önce hareketleri durdurup son kontrolü yap.")
    try:
        sessions = sb.table("koza_count_sessions").select("*").eq("status", "open").limit(1).execute().data
        active = sessions[0] if sessions else None
    except Exception:
        st.error("Depo sayımı tablolarına erişilemedi. Supabase'de Depo_Sayimi_Kurulum.sql komutunun başarılı çalıştığını kontrol edin.")
        return
    if not active:
        try:
            last = sb.table("koza_count_sessions").select("*").eq("status", "applied").order(
                "applied_at", desc=True).limit(1).execute().data
            if last:
                st.success("Önceki depo sayımı tamamlandı.")
                last_lines = count_fetch_lines(sb, last[0]["id"])
                report = [{
                    "SKU": l["sku"], "Barkod": l.get("barcode"), "Ürün adı": l["product_name"],
                    "Sayım öncesi stok": l.get("reference_stock"), "Sayılan stok": l.get("counted_quantity"),
                    "Fark": l["counted_quantity"] - l["reference_stock"]
                } for l in last_lines if l.get("counted_quantity") is not None and l.get("reference_stock") is not None]
                st.download_button("Son tamamlanan sayım raporunu indir", count_csv(report),
                                   "koza_tamamlanan_sayim.csv", "text/csv")
        except Exception:
            st.caption("Önceki sayım raporu getirilemedi.")
        st.write(f"Mevcut {len(rows)} ürün çeşidi için yeni bir sayım başlatabilirsiniz.")
        if st.button("Depo sayımını başlat", disabled=not rows):
            try:
                sb.rpc("koza_count_start").execute()
                st.session_state["notice"] = "Depo sayımı başlatıldı. Merkez stoklar değiştirilmedi."
                st.rerun()
            except Exception:
                st.error("Sayım başlatılamadı. Bağlantıyı kontrol edin.")
        return

    sid = active["id"]
    try:
        lines = count_fetch_lines(sb, sid)
    except Exception:
        st.error("Sayım listesi getirilemedi.")
        return
    report = count_report(lines, rows)
    line_by_sku = {r["sku"]: r for r in lines}
    product_by_sku = {r["sku"]: r for r in rows}
    done = sum(r["Durum"] == "Sayıldı" for r in report)
    uncounted = sum(r["Durum"] == "Sayılmadı" for r in report)
    stale = sum(r["Durum"] == "Yeniden sayılacak" for r in report)
    missing = sum(r["Durum"] == "Ürün kaydı yok" for r in report)
    new_skus = set(product_by_sku) - set(line_by_sku)
    cols = st.columns(3)
    cols[0].metric("Tamamlanan ürün", f"{done}/{len(lines)}")
    cols[1].metric("Sayılmayan ürün", uncounted + len(new_skus))
    cols[2].metric("Yeniden sayılacak", stale)
    st.progress(done / len(lines) if lines else 0.0)
    st.caption("Fiziksel olarak bulunan toplam adet (girilen kayıtlar): " +
               str(sum(l.get("counted_quantity") or 0 for l in lines)))
    if new_skus:
        st.warning(f"Sayım başladıktan sonra {len(new_skus)} yeni ürün eklenmiş.")
        if st.button("Yeni ürünleri de sayıma ekle"):
            try:
                sb.rpc("koza_count_start").execute()
                st.rerun()
            except Exception:
                st.error("Yeni ürünler sayıma eklenemedi.")
    if missing:
        st.error(f"Sayım listesindeki {missing} ürün artık merkez listede yok; son onay engellendi.")
    if stale:
        st.warning("Sayım kaydından sonra merkez ürün bilgisi değişmiş. Etkilenen ürünleri yeniden sayıp kaydet.")

    st.subheader("Barkodla sayım kaydet")
    q = st.text_input("Barkodu okut veya ürün adı / SKU yaz", key="count_query")
    candidates = find_products([product_by_sku[s] for s in line_by_sku if s in product_by_sku], q)
    exact = [r for r in candidates if q.strip() and normalized_barcode(r.get("barcode")) == normalized_barcode(q)]
    if exact:
        candidates = exact
    if not q.strip():
        st.caption("Barkodu klavye tipi barkod okuyucu ile okutabilir veya ürün adını yazabilirsiniz.")
    if len(exact) > 1:
        st.warning("Bu barkod birden fazla SKU'ya ait. Doğru ürünü seç.")
    selected = pick_product(candidates, "count_product") if q.strip() else None
    if selected:
        sku = selected["sku"]
        line = line_by_sku[sku]
        st.write(f"**{selected['name']}**")
        st.caption(f"Barkod: {selected['barcode']} · SKU: {sku}")
        status = count_status(line, selected)
        a, b = st.columns(2)
        a.metric("Mevcut merkez stok", selected.get("stock"))
        b.metric("Önceki sayım adedi", line["counted_quantity"] if line.get("counted_quantity") is not None else "—")
        st.caption("Durum: " + status)
        with st.form("count_qty_" + sid + "_" + sku, clear_on_submit=True):
            qty = st.number_input("Fiziksel olarak sayılan toplam adet (stok yoksa 0)", min_value=0,
                                  max_value=INT_MAX, value=None, step=1, placeholder="Adet gir")
            confirmed = st.checkbox("Fiziksel adedi kontrol ettim.")
            if st.form_submit_button("Sayım kaydını sakla"):
                if qty is None or not confirmed:
                    st.error("Fiziksel adedi girip kontrol kutusunu işaretleyin.")
                else:
                    try:
                        sb.rpc("koza_count_record", {
                            "p_session": sid, "p_sku": sku, "p_quantity": int(qty)
                        }).execute()
                        st.session_state["notice"] = f"{sku}: {int(qty)} adet sayım kaydedildi. Merkez stok değişmedi."
                        st.rerun()
                    except Exception:
                        st.error("Sayım kaydı doğrulanamadı. İşlemi tekrar etmeden önce mevcut kaydı kontrol edin.")

    st.subheader("Sayım listesi")
    filt = st.radio("Liste filtresi", ["Tümü", "Sayılmadı", "Sayıldı", "Yeniden sayılacak", "Farklı stok"],
                    horizontal=True, key="count_filter")
    visible = report
    if filt == "Farklı stok":
        visible = [r for r in report if r["Fark"] is not None and r["Fark"] != 0]
    elif filt != "Tümü":
        visible = [r for r in report if r["Durum"] == filt]
    st.dataframe(pd.DataFrame(visible, columns=["SKU", "Barkod", "Ürün adı", "Merkez stok",
                                                "Fiziksel sayım", "Fark", "Durum"]),
                 hide_index=True, use_container_width=True)
    st.download_button("Sayım raporunu CSV indir", count_csv(report), "koza_depo_sayimi.csv", "text/csv")

    st.subheader("Sayımı tamamla ve merkez stoğa uygula")
    ready = bool(lines) and done == len(lines) and not new_skus and not missing and not stale
    if not ready:
        st.info("Bütün ürünler sayılmadan ve değişen kayıtlar yeniden kontrol edilmeden stok güncellemesi yapılamaz.")
        return
    delta = sum(r["Fark"] or 0 for r in report)
    changes = sum(r["Fark"] != 0 for r in report)
    st.write(f"Değişecek ürün çeşidi: {changes} · Toplam adet farkı: {delta:+d}")
    st.warning("Bu işlem tüm merkez stokları fiziksel sayımla eşitler. Trendyol ve diğer satış kanallarına güncelleme göndermez.")
    with st.form("count_finish_" + sid):
        checked = st.checkbox("Depodaki giriş-çıkışları durdurdum, tüm sayıların güncel olduğunu kontrol ettim.")
        phrase = st.text_input('Onay için SAYIMI ONAYLIYORUM yaz')
        if st.form_submit_button("Sayımı tamamla ve stokları güncelle"):
            if not checked or phrase.strip() != "SAYIMI ONAYLIYORUM":
                st.error("İki onay koşulunu da tamamlayın.")
            else:
                try:
                    result = sb.rpc("koza_count_apply", {"p_session": sid}).execute()
                    st.session_state["notice"] = f"Sayım tamamlandı. Değişen stok kaydı: {result.data}. Trendyol'a veri gönderilmedi."
                    st.rerun()
                except Exception:
                    st.error("Sayım uygulanamadı veya sonuç doğrulanamadı. Sayfayı yenileyip sayım durumunu kontrol edin. Eksik veya değişen kayıt varsa veritabanı güncellemeyi tamamen engeller.")


def main():
    try:
        sb = get_supabase()
        rows = fetch_rows(sb)
        df = as_frame(rows)
    except Exception:
        st.error("Veritabanına bağlanılamadı. Secrets ve bağlantı ayarlarını kontrol edin.")
        st.stop()

    st.title("📦 Koza Dükkan")
    st.caption("Stok ve ürün yönetimi · 10 satış kanalı")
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
        count_page(sb, rows)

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
