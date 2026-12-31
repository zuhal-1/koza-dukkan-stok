import io
import uuid
import hashlib
import re
from datetime import datetime, timezone, timedelta, date
import base64
import json
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_CEILING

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


def stock_photo_input(prefix="stock"):
    if st.checkbox("📷 Telefon kamerasıyla barkod okut", key=f"{prefix}_camera_enabled"):
        st.caption("Barkodu kadraja sığdır, net göründüğünde fotoğraf çek. Kamera izni istenirse izin ver.")
        photo = st.camera_input("Barkod fotoğrafı", key=f"{prefix}_camera_photo")
        if photo is None:
            st.session_state.pop(f"{prefix}_camera_digest", None)
            st.session_state.pop(f"{prefix}_camera_result", None)
        else:
            photo_bytes = photo.getvalue()
            digest = hashlib.sha256(photo_bytes).hexdigest()
            if st.session_state.get(f"{prefix}_camera_digest") != digest:
                st.session_state[f"{prefix}_camera_digest"] = digest
                # Clear a previous product so an unreadable photo cannot select stale stock.
                st.session_state[f"{prefix}_barcode"] = ""
                try:
                    codes = decode_barcode_photo(photo_bytes)
                    if len(codes) == 1:
                        st.session_state[f"{prefix}_barcode"] = codes[0]
                        result = ("success", "Barkod okundu: " + codes[0])
                    elif len(codes) > 1:
                        result = ("warning", "Birden fazla barkod bulundu. Yalnızca ürün barkodunu kadraja alıp yeniden çek veya barkodu elle gir.")
                    else:
                        result = ("warning", "Barkod okunamadı. Işığı ve fotoğrafın netliğini kontrol edip tekrar dene.")
                except ImportError:
                    result = ("warning", "Kamera okuyucu paketi henüz kurulmamış. Manuel barkod girişi kullanılabilir.")
                except Exception:
                    result = ("warning", "Fotoğraf işlenemedi. Yeni fotoğraf çek veya barkodu elle gir.")
                st.session_state[f"{prefix}_camera_result"] = result
            status = st.session_state.get(f"{prefix}_camera_result")
            if status:
                (st.success if status[0] == "success" else st.warning)(status[1])
    else:
        st.session_state.pop(f"{prefix}_camera_digest", None)
        st.session_state.pop(f"{prefix}_camera_result", None)


def stock_camera_input(prefix="stock"):
    # The live component only fills the barkod widget. Stock changes remain in the existing confirmed form.
    try:
        from streamlit.components import v2
        scanner = v2.component(
            "koza_live_barcode",
            html="<div class=\"koza-live\">\n  <div class=\"actions\"><button id=\"start\" type=\"button\">📷 Arka kamerayı aç</button><button id=\"stop\" type=\"button\" disabled>Kapat</button></div>\n  <div id=\"preview\" hidden><video id=\"video\" playsinline muted autoplay></video><div class=\"scanline\" aria-hidden=\"true\"></div></div>\n  <div id=\"status\" role=\"status\" aria-live=\"polite\">Kamerayı açıp barkod çizgilerini kadraja al.</div>\n</div>",
            css=".koza-live {font: inherit; color: var(--st-text-color); display:grid; gap:.55rem;}\n.actions {display:flex; gap:.5rem; flex-wrap:wrap;}\nbutton {padding:.65rem 1rem; border:1px solid var(--st-primary-color); border-radius:.55rem; font:inherit; cursor:pointer;}\n#start {background:var(--st-primary-color); color:white;} #stop {background:transparent; color:inherit;}\nbutton:disabled {opacity:.45;cursor:default;}\n#preview {width:100%; max-width:640px; position:relative;background:#151515;overflow:hidden;border-radius:.65rem;}\n#preview[hidden] {display:none} video {width:100%; max-height:48vh; display:block; object-fit:contain;}\n.scanline {position:absolute;top:50%;left:10%;right:10%;height:2px;background:#34d399;pointer-events:none;}\n#status {font-size:.9rem; line-height:1.4; overflow-wrap:anywhere;}",
            js="export default function({parentElement, setTriggerValue}) {\n  const start = parentElement.querySelector(\"#start\");\n  const stop = parentElement.querySelector(\"#stop\");\n  const preview = parentElement.querySelector(\"#preview\");\n  const video = parentElement.querySelector(\"#video\");\n  const status = parentElement.querySelector(\"#status\");\n  let stream = null, controls = null, timer = null, watchdog = null;\n  let generation = 0, active = false;\n  let libraryPromise = null;\n\n  function stopTracks(value) {\n    if (value && value.getTracks) value.getTracks().forEach(t => t.stop());\n  }\n  function stopScan(message) {\n    generation += 1;\n    active = false;\n    clearTimeout(timer); clearTimeout(watchdog);\n    if (controls) {\n      try { Promise.resolve(controls.stop()).catch(()=>{}); } catch (_) {}\n      controls = null;\n    }\n    stopTracks(stream); stopTracks(video.srcObject);\n    stream = null; video.srcObject = null;\n    preview.hidden = true; start.disabled = false; stop.disabled = true;\n    if (message) status.textContent = message;\n  }\n  function loadLibrary() {\n    if (window.ZXingBrowser?.BrowserMultiFormatReader) return Promise.resolve(window.ZXingBrowser);\n    if (libraryPromise) return libraryPromise;\n    libraryPromise = new Promise((resolve, reject) => {\n      const script = document.createElement(\"script\");\n      let settled = false;\n      const finish = (error) => {\n        if (settled) return;\n        settled = true; clearTimeout(timeout);\n        if (error) { script.remove(); reject(error); }\n        else resolve(window.ZXingBrowser);\n      };\n      const timeout = setTimeout(()=>finish(new Error(\"library_timeout\")), 12000);\n      script.src = \"https://unpkg.com/@zxing/browser@0.1.5/umd/zxing-browser.min.js\";\n      script.async = true;\n      script.onload = () => window.ZXingBrowser?.BrowserMultiFormatReader\n        ? finish(null) : finish(new Error(\"library_missing\"));\n      script.onerror = () => finish(new Error(\"library_error\"));\n      document.head.appendChild(script);\n    }).catch(error => { libraryPromise = null; throw error; });\n    return libraryPromise;\n  }\n  function accept(code, token) {\n    const clean = String(code || \"\").trim();\n    if (!active || token !== generation || !clean || clean.length > 256) return;\n    stopScan(\"Barkod okundu: \" + clean);\n    setTriggerValue(\"barcode\", clean);\n  }\n  async function scanZXing(token) {\n    const library = await loadLibrary();\n    if (!active || token !== generation || !stream) return;\n    const reader = new library.BrowserMultiFormatReader();\n    const returned = await reader.decodeFromStream(stream, video, (result, _err, ctrl) => {\n      if (!active || token !== generation) {\n        try { Promise.resolve(ctrl.stop()).catch(()=>{}); } catch (_) {}\n        return;\n      }\n      if (result) accept(result.getText(), token);\n    });\n    if (!active || token !== generation) {\n      try { await returned.stop(); } catch (_) {}\n    } else controls = returned;\n  }\n  function scanNative(detector, token) {\n    if (!active || token !== generation) return;\n    timer = setTimeout(async () => {\n      if (!active || token !== generation) return;\n      try {\n        if (video.readyState >= 2) {\n          const results = await detector.detect(video);\n          if (!active || token !== generation) return;\n          const codes = [...new Set(results.map(x => x.rawValue).filter(Boolean))];\n          if (codes.length === 1) { accept(codes[0], token); return; }\n          if (codes.length > 1) status.textContent = \"Kadrajda birden fazla barkod var. Tek ürünü göster.\";\n          else status.textContent = \"Barkod çizgilerini yeşil çizgide netleştir.\";\n        }\n        scanNative(detector, token);\n      } catch (_) {\n        try { await scanZXing(token); }\n        catch (_) { if (active && token === generation) stopScan(\"Canlı tarayıcı yüklenemedi. Fotoğraf veya manuel giriş kullan.\"); }\n      }\n    }, 150);\n  }\n  start.onclick = async () => {\n    if (active) return;\n    const token = ++generation; active = true;\n    start.disabled = true; stop.disabled = false; preview.hidden = false;\n    status.textContent = \"Kamera izni bekleniyor…\";\n    try {\n      if (!navigator.mediaDevices?.getUserMedia) throw new Error(\"camera_unsupported\");\n      const opened = await navigator.mediaDevices.getUserMedia({\n        audio: false,\n        video: {facingMode: {ideal:\"environment\"}, width:{ideal:1920}, height:{ideal:1080}}\n      });\n      if (!active || token !== generation) {stopTracks(opened);return;}\n      stream = opened; video.srcObject = stream; video.muted = true;\n      await video.play();\n      if (!active || token !== generation) {stopTracks(opened);return;}\n      status.textContent = \"Barkodu yeşil çizgiye getir; fotoğraf çekmene gerek yok.\";\n      watchdog=setTimeout(()=>{if(active && token === generation)stopScan(\"Barkod bulunamadı. Tekrar açabilir veya fotoğraf seçeneğini kullanabilirsin.\");},60000);\n      if (\"BarcodeDetector\" in window) {\n        try {\n          const formats = await window.BarcodeDetector.getSupportedFormats();\n          const allowed = [\"ean_13\",\"ean_8\",\"upc_a\",\"upc_e\",\"code_128\",\"code_39\",\"code_93\",\"itf\",\"codabar\"];\n          const supported=allowed.filter(x=>formats.includes(x));\n          if (supported.length) { scanNative(new window.BarcodeDetector({formats:supported}),token); return; }\n        } catch (_) {}\n      }\n      await scanZXing(token);\n    } catch (error) {\n      if (!active || token !== generation) return;\n      const name=error?.name;\n      stopScan(name===\"NotAllowedError\" ? \"Kamera izni reddedildi. Safari/Chrome ayarından izin ver.\" :\n        name===\"NotFoundError\" ? \"Kamera bulunamadı. Fotoğraf veya manuel giriş kullan.\" :\n        \"Kamera ya da okuyucu başlatılamadı. Fotoğraf veya manuel giriş kullan.\");\n    }\n  };\n  stop.onclick = () => stopScan(\"Kamera kapatıldı.\");\n  const hide = () => { if (document.hidden) stopScan(\"Kamera kapatıldı.\"); };\n  document.addEventListener(\"visibilitychange\", hide);\n  return () => {\n    document.removeEventListener(\"visibilitychange\",hide);\n    stopScan(); start.onclick=null; stop.onclick=null;\n  };\n}",
        )
        result = scanner(key=f"koza_live_scanner_{prefix}", on_barcode_change=lambda: None)
        scanned = getattr(result, "barcode", None)
        if isinstance(scanned, str) and scanned.strip():
            st.session_state[f"{prefix}_barcode"] = normalized_barcode(scanned)
        with st.expander("Fotoğrafla barkod okuma (alternatif)"):
            stock_photo_input(prefix)
    except Exception:
        st.caption("Canlı kamera bu sürümde kullanılamıyor. Fotoğraf veya manuel girişle devam edebilirsin.")
        stock_photo_input(prefix)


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
    if isinstance(sb,StockAuditClient) and "stock" in fields:
        return sb.audited_update(original,fields)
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
        if isinstance(sb,StockAuditClient):
            inserted += sb.audited_insert(batch)
        else:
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
        cost = st.text_input("Alış fiyatı (KDV dahil TL)", value=format_number(item.get("cost"), 3))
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
                record={**defaults(), **data, "sku":sku_value,"stock":int(stock),"updated_at":now()}
                if isinstance(sb,StockAuditClient):
                    sb.audited_insert([record])
                else:
                    result=sb.table("products").insert(record).execute()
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


# Birleşik sipariş önizlemesi: sadece GET; veritabanına veya pazaryerine yazmaz.
ORDER_STORES = {"koza": "Koza Dükkan", "esare": "E Sare Kozmetik"}
ORDER_STATUS_LABELS = {
    "Created": "Yeni sipariş", "Picking": "Hazırlanıyor", "Invoiced": "Faturalandı",
    "Shipped": "Kargoda", "Delivered": "Teslim edildi", "Cancelled": "İptal",
    "Canceled": "İptal", "UnPacked": "Paket ayrıldı", "UnSupplied": "Tedarik edilemedi",
    "Returned": "İade", "Undelivered": "Teslim edilemedi",
    "Awaiting": "Onay bekliyor", "Verified": "Ödeme/onay bekliyor",
    "Unverified": "Onaylanmadı", "AtCollectionPoint": "Teslim noktasında",
}
ORDER_STATUS_GROUPS = {
    "Tümü": None,
    "Hazırlanacak": {"Created", "Picking", "Invoiced"},
    "Kargoda / teslim noktasında": {"Shipped", "AtCollectionPoint"},
    "Teslim edildi": {"Delivered"},
    "İptal / iade / tedarik edilemeyen": {
        "Cancelled", "Canceled", "Returned", "Undelivered", "UnSupplied", "UnPacked",
    },
    "Onay bekleyen": {"Awaiting", "Verified", "Unverified"},
}
ORDER_TZ = timezone(timedelta(hours=3))


def order_value(value):
    # Sadece beklenen temel API alanları; ham paket veya müşteri bilgisi saklanmaz.
    return str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def order_int(value):
    try:
        if isinstance(value, bool):
            return None
        n = int(value)
        return n if n >= 0 and (isinstance(value, (int, str)) or n == value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def order_date_label(value):
    # Trendyol orderDate alanı GMT+3'e kaydırılmış milisaniye cinsindendir.
    try:
        ms = int(value)
        if ms <= 0:
            return ""
        return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def order_safe_package(raw, store):
    if not isinstance(raw, dict):
        return None
    package_id = order_value(raw.get("shipmentPackageId")) or order_value(raw.get("id"))
    if not package_id:
        return None
    order_lines = []
    raw_lines = raw.get("lines")
    if not isinstance(raw_lines, list):
        raw_lines = []
    for line in raw_lines:
        if not isinstance(line, dict):
            continue
        order_lines.append({
            "Barkod": order_value(line.get("barcode")),
            "Ürün adı": order_value(line.get("productName")),
            "Adet": order_int(line.get("quantity")),
            "Satır durumu": order_value(line.get("orderLineItemStatusName")),
        })
    return {
        "store": store, "package_id": package_id,
        "order_no": order_value(raw.get("orderNumber")),
        "status": order_value(raw.get("shipmentPackageStatus")) or order_value(raw.get("status")),
        "date": order_date_label(raw.get("orderDate")),
        "lines": order_lines,
    }


def fetch_combined_orders(store, start_ms, end_ms):
    # Paket kimlikleri yalnızca aynı mağaza içinde tekilleştirilir.
    packages = {}
    warnings = []
    size = 200
    expected_total = None
    reached_end = False
    for page_number in range(50):
        try:
            data = trendyol_get("orders", {
                "startDate": start_ms, "endDate": end_ms,
                "page": page_number, "size": size,
                "orderByField": "PackageLastModifiedDate", "orderByDirection": "DESC",
            }, store)
        except ValueError as exc:
            warnings.append(str(exc))
            break
        except Exception:
            warnings.append("Sipariş yanıtı alınamadı.")
            break
        expected_total = order_int(data.get("totalElements"))
        total_pages = order_int(data.get("totalPages"))
        content = data["content"]
        added = 0
        for raw in content:
            p = order_safe_package(raw, store)
            if p is None:
                if "Bazı paketlerin kimliği okunamadı." not in warnings:
                    warnings.append("Bazı paketlerin kimliği okunamadı.")
                continue
            if p["package_id"] not in packages:
                packages[p["package_id"]] = p
                added += 1
            elif "Sorgu sırasında tekrarlanan paket bulundu; listeyi yenileyerek kontrol edin." not in warnings:
                warnings.append("Sorgu sırasında tekrarlanan paket bulundu; listeyi yenileyerek kontrol edin.")
        if total_pages is not None and page_number + 1 >= total_pages:
            reached_end = True
            break
        if not content or (total_pages is None and len(content) < size):
            reached_end = True
            break
        if not added:
            warnings.append("Sonraki sayfada yeni paket bulunamadı; sorgu durduruldu.")
            break
    if not reached_end and not warnings:
        warnings.append("Sayfa sınırına ulaşıldı. Daha kısa bir tarih aralığı seçin.")
    if expected_total is not None and len(packages) != expected_total:
        warnings.append("Gelen benzersiz paket sayısı API'nin bildirdiği toplamla aynı değil.")
    return list(packages.values()), warnings


def combined_order_entries(packages, rows):
    entries = []
    for p in packages:
        for line in p["lines"] or [{"Barkod": "", "Ürün adı": "", "Adet": None, "Satır durumu": ""}]:
            entries.append({
                "Mağaza": ORDER_STORES[p["store"]],
                "Sipariş no": p["order_no"], "Paket no": p["package_id"],
                "Sipariş tarihi": p["date"],
                "Paket durumu": ORDER_STATUS_LABELS.get(p["status"], p["status"] or "Bilinmiyor"),
                **line,
                "Satır durumu": ORDER_STATUS_LABELS.get(line["Satır durumu"], line["Satır durumu"]),
            })
    return match_trendyol(rows, entries)


def combined_orders_page(rows):
    st.subheader("Siparişler")
    st.info("Sadece okuma modu. Siparişler ortak depo ile barkod üzerinden karşılaştırılır. Hiçbir stok veya fiyat değiştirilmez.")
    stores = st.multiselect("Mağazalar", list(ORDER_STORES), default=list(ORDER_STORES),
                            format_func=lambda key: ORDER_STORES[key], key="combined_orders_stores")
    current = datetime.now(ORDER_TZ)
    today = current.date()
    a, b = st.columns(2)
    start = a.date_input("Başlangıç", today - timedelta(days=6), min_value=today - timedelta(days=29),
                         max_value=today, key="combined_orders_start")
    end = b.date_input("Bitiş", today, min_value=today - timedelta(days=29),
                       max_value=today, key="combined_orders_end")
    valid = bool(stores) and start <= end and (end - start).days <= 13
    if not valid:
        st.warning("En az bir mağaza ve en fazla 14 günlük geçerli tarih aralığı seçin.")
    st.caption("Sorgu aralığı Trendyol API'sine gönderilir; bu aralıkta güncellenen eski siparişler de gelebilir.")
    signature = (tuple(stores), start.isoformat(), end.isoformat())
    if st.button("Siparişleri getir / yenile", type="primary", disabled=not valid):
        st.session_state.pop("combined_orders_result", None)
        start_dt = datetime.combine(start, datetime.min.time(), tzinfo=ORDER_TZ)
        end_dt = min(datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=ORDER_TZ)
                     - timedelta(milliseconds=1), current)
        all_packages = []
        status = {}
        for store in stores:
            with st.spinner(f"{ORDER_STORES[store]} siparişleri getiriliyor..."):
                packages, warnings = fetch_combined_orders(store, int(start_dt.timestamp() * 1000),
                                                           int(end_dt.timestamp() * 1000))
            all_packages.extend(packages)
            status[store] = (len(packages), warnings)
        st.session_state["combined_orders_result"] = (
            signature, all_packages, status, datetime.now(ORDER_TZ).strftime("%d.%m.%Y %H:%M"),
        )
    saved = st.session_state.get("combined_orders_result")
    if not valid or not saved or saved[0] != signature:
        st.caption("Seçilen mağaza ve tarihler için siparişleri getir.")
        return
    _, packages, status, fetched_at = saved
    st.caption(f"Son sorgu: {fetched_at} · Türkiye saati")
    for store, (count, warnings) in status.items():
        if warnings:
            st.warning(f"{ORDER_STORES[store]}: {count} paket alındı. Sonuç eksik olabilir. " + " ".join(warnings))
        else:
            st.success(f"{ORDER_STORES[store]}: {count} paket alındı.")
    group = st.selectbox("Sipariş durumu", list(ORDER_STATUS_GROUPS), key="combined_orders_group")
    query = st.text_input("Sipariş no, barkod veya ürün adı ara", key="combined_orders_search").strip().casefold()
    selected_statuses = ORDER_STATUS_GROUPS[group]
    shown_packages = [p for p in packages if selected_statuses is None or p["status"] in selected_statuses]
    if query:
        shown_packages = [p for p in shown_packages if query in p["order_no"].casefold()
                          or query in p["package_id"].casefold()
                          or any(query in line["Barkod"].casefold() or query in line["Ürün adı"].casefold()
                                 for line in p["lines"])]
    shown_packages.sort(key=lambda p: (p["date"], p["order_no"]), reverse=True)
    entries = combined_order_entries(shown_packages, rows)
    only_unmatched = st.checkbox("Sadece eşleşmeyen barkodlar", key="combined_orders_unmatched")
    if only_unmatched:
        entries = [e for e in entries if e["Eşleşme"] != "Eşleşti"]
    order_keys = {(e["Mağaza"], e["Sipariş no"] or e["Paket no"]) for e in entries}
    package_keys = {(e["Mağaza"], e["Paket no"]) for e in entries}
    a, b, c = st.columns(3)
    a.metric("Sipariş", len(order_keys))
    b.metric("Paket", len(package_keys))
    c.metric("Gösterilen ürün adedi", sum(e["Adet"] or 0 for e in entries))
    st.caption("Adetler seçilen durumları içerir; bu rakam stoktan düşülecek miktar değildir.")
    if entries:
        st.dataframe(pd.DataFrame(entries), hide_index=True, use_container_width=True)
        unmatched = sum(e["Eşleşme"] != "Eşleşti" for e in entries)
        if unmatched:
            st.warning(f"{unmatched} satırda barkod eşleşmesi yok veya birden fazla ürün var. Otomatik işlem yapılmaz.")
    else:
        st.info("Bu seçime ait sipariş bulunamadı.")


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


# Mal alımı: KDV dahil birim fiyat ve işlemsel ağırlıklı ortalama.
PURCHASE_INVOICES = "koza_purchase_invoices"
PURCHASE_LINES = "koza_purchase_lines"
PURCHASE_BUCKET = "koza-purchase-invoices"
PURCHASE_HEADER = "id,supplier,invoice_no,invoice_date,note,gross_total,created_at,document_path,document_name,document_mime"


def purchase_decimal(value):
    return Decimal(str(value))


def purchase_money(value, places=2):
    return f"{purchase_decimal(value):.{places}f}".replace(".", ",") + " TL"


def purchase_preview(lines, rows):
    by_sku = {r["sku"]: r for r in rows}
    groups = {}
    total = Decimal("0")
    zero = False
    for line in lines:
        row = by_sku.get(line["sku"])
        if not row or line["barcode"] != row.get("barcode") or row.get("vat") is None or purchase_decimal(line["vat"]) != purchase_decimal(row["vat"]):
            raise ValueError("Bir ürünün barkodu veya KDV bilgisi değişmiş. İlgili satırı kaldırıp yeniden ekleyin.")
        qty = int(line["quantity"])
        unit = purchase_decimal(line["unit_gross"])
        zero = zero or unit == 0
        total += (qty * unit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        group = groups.setdefault(line["sku"], {"row": row, "qty": 0, "value": Decimal("0")})
        group["qty"] += qty
        group["value"] += qty * unit
    preview = []
    for group in groups.values():
        row = group["row"]
        old = int(row.get("stock") or 0)
        if old < 0 or (old > 0 and row.get("cost") is None):
            raise ValueError("Mevcut stok veya maliyet eksik. Ürün Yönetimi bölümünden düzeltin.")
        cost = purchase_decimal(row.get("cost") or 0)
        new = old + group["qty"]
        if new > INT_MAX or cost < 0:
            raise ValueError("Stok veya maliyet sınırı aşılıyor.")
        zero = zero or (old > 0 and cost == 0)
        average = ((old * cost + group["value"]) / new).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        preview.append({"Ürün Adı": row["name"], "Barkod": row["barcode"], "Eski Stok": old,
                        "Gelen Adet": group["qty"], "Yeni Stok": new,
                        "Eski Maliyet (KDV Dahil)": float(cost),
                        "Yeni Ortalama Maliyet (KDV Dahil)": float(average)})
    return preview, total, zero


def purchase_submit(sb):
    """Retry only the frozen request, so a lost response cannot double stock."""
    payload = st.session_state["purchase_pending"]
    try:
        result = sb.rpc("koza_purchase_receive", payload).execute().data
        if isinstance(result, list) and len(result) == 1:
            result = result[0]
        if not isinstance(result, dict) or str(result.get("id")) != payload["p_id"]:
            raise RuntimeError("Kayıt yanıtı doğrulanamadı.")
    except Exception as exc:
        code = str(getattr(exc, "code", ""))
        if code == "23505":
            st.session_state.pop("purchase_pending", None)
            st.error("Bu tedarikçi, tarih ve fatura numarasıyla kayıt zaten var. Alış Geçmişi'nden kontrol edin; stok ikinci kez eklenmedi.")
        elif code == "P0001":
            st.session_state.pop("purchase_pending", None)
            st.error("Fatura kaydedilmedi. " + str(getattr(exc, "message", "Ürün ve fatura bilgilerini kontrol edin.")))
        elif code in {"42501", "42P01", "42883", "PGRST202", "22003", "22P02"}:
            st.session_state.pop("purchase_pending", None)
            st.error("Fatura kaydedilmedi. Mal Alımı SQL kurulumunu ve veri biçimini kontrol edin.")
        else:
            st.error("Kayıt sonucu belirsiz. Aynı faturayı yeniden oluşturmayın; aşağıdaki doğrulama düğmesini kullanın.")
        return
    st.session_state.pop("purchase_pending", None)
    st.session_state.pop("purchase_draft", None)
    st.session_state.pop("purchase_draft_id", None)
    st.session_state["purchase_notice"] = "Fatura kaydedildi. Merkez stok ve KDV dahil ortalama alış maliyetleri güncellendi. Fatura belgesini Alış Geçmişi'nde ekleyebilirsin."
    st.session_state["purchase_last_invoice"] = payload["p_id"]
    st.session_state["purchase_open_history"] = True
    st.rerun()


def purchase_document(sb, invoice):
    iid = invoice["id"]
    path = invoice.get("document_path")
    bucket = sb.storage.from_(PURCHASE_BUCKET)
    if path:
        st.write("Fatura belgesi:", invoice.get("document_name") or "Fatura")
        if st.button("Fatura belgesini hazırla", key="purchase_download_" + iid):
            try:
                st.session_state["purchase_document_ready"] = (iid, bucket.download(path))
            except Exception:
                st.error("Fatura belgesi indirilemedi.")
        ready = st.session_state.get("purchase_document_ready")
        if ready and ready[0] == iid:
            st.download_button("Fatura belgesini indir", ready[1], file_name=invoice.get("document_name") or "fatura",
                               mime=invoice.get("document_mime") or "application/octet-stream", key="purchase_download_file_" + iid)
        return
    st.caption("PDF, JPG veya PNG; en fazla 10 MB. Belge eklemek stoğu tekrar artırmaz.")
    doc = st.file_uploader("Fatura fotoğrafı veya PDF", type=["pdf","jpg","jpeg","png"], key="purchase_file_" + iid)
    if doc is not None and st.button("Fatura belgesini kaydet", key="purchase_attach_" + iid):
        data = doc.getvalue()
        mime, ext = ("application/pdf", "pdf") if data.startswith(b"%PDF-") else (
            ("image/png", "png") if data.startswith(b"\x89PNG\r\n\x1a\n") else (
            ("image/jpeg", "jpg") if data.startswith(b"\xff\xd8\xff") else ("", "")))
        if not mime or not 0 < len(data) <= 10 * 1024 * 1024:
            st.error("Geçerli PDF, JPG veya PNG dosyası seçin (en fazla 10 MB).")
            return
        name = re.sub(r"[^\w.() -]", "_", str(doc.name).split("/")[-1].split("\\")[-1])[:160] or ("fatura." + ext)
        doc_path = iid + "/" + hashlib.sha256(data).hexdigest() + "." + ext
        try:
            # Same content always has the same path; retries are safe.
            bucket.upload(path=doc_path, file=data, file_options={"content-type":mime,"upsert":"true"})
            sb.table(PURCHASE_INVOICES).update({"document_path":doc_path,"document_name":name,"document_mime":mime}).eq("id",iid).is_("document_path","null").execute()
            check = sb.table(PURCHASE_INVOICES).select("document_path").eq("id",iid).execute().data
            if not check or check[0]["document_path"] != doc_path:
                st.warning("Bu faturaya başka bir belge eklenmiş olabilir. Geçmişi yenileyin.")
                return
            st.session_state["purchase_notice"] = "Fatura belgesi kaydedildi."
            st.rerun()
        except Exception:
            st.error("Belge kaydı doğrulanamadı. Fatura ve stok kaydı etkilenmedi; aynı belgeyi yeniden deneyebilirsin.")


def purchase_history(sb):
    st.subheader("Alış Geçmişi")
    q = st.text_input("Tedarikçi veya fatura numarası ara", key="purchase_history_search").strip().casefold()
    try:
        invoices = sb.table(PURCHASE_INVOICES).select(PURCHASE_HEADER).order("created_at",desc=True).limit(200).execute().data
    except Exception:
        st.error("Alış geçmişi açılamadı. Mal Alımı SQL kurulumunu kontrol edin.")
        return
    st.caption("Son 200 fatura. Barkodla ürün alış geçmişini de arayabilirsin.")
    selected_rows = [i for i in invoices if not q or q in (i["supplier"] + " " + i["invoice_no"]).casefold()]
    if selected_rows:
        st.dataframe(pd.DataFrame([{"Tedarikçi":i["supplier"],"Fatura No":i["invoice_no"],
            "Tarih":i["invoice_date"],"KDV Dahil Toplam":float(i["gross_total"]),
            "Belge":"Var" if i.get("document_path") else "—"} for i in selected_rows]),
            hide_index=True,use_container_width=True)
        by_id = {i["id"]:i for i in selected_rows}
        ids = list(by_id)
        last = st.session_state.pop("purchase_last_invoice", None)
        if last in by_id:
            st.session_state["purchase_history_invoice"] = last
        if st.session_state.get("purchase_history_invoice") not in by_id:
            st.session_state["purchase_history_invoice"] = ids[0]
        iid = st.selectbox("Fatura ayrıntısı",ids,key="purchase_history_invoice",
            format_func=lambda i: f"{by_id[i]['invoice_date']} | {by_id[i]['supplier']} | {by_id[i]['invoice_no']}")
        invoice = by_id[iid]
        st.write("Not:",invoice.get("note") or "—")
        try:
            lines = sb.table(PURCHASE_LINES).select("*").eq("invoice_id",iid).order("line_no").limit(500).execute().data
            st.dataframe(pd.DataFrame(lines).reindex(columns=["product_name","barcode","quantity","unit_gross","vat","gross_total","stock_before","stock_after","cost_before","cost_after"]).rename(columns={
                "product_name":"Ürün Adı","barcode":"Barkod","quantity":"Adet","unit_gross":"Birim Alış (KDV Dahil)",
                "vat":"KDV (%)","gross_total":"Satır Toplamı (KDV Dahil)","stock_before":"Önceki Stok",
                "stock_after":"Yeni Stok","cost_before":"Önceki Maliyet","cost_after":"Yeni Ortalama Maliyet"}),
                use_container_width=True,hide_index=True)
            purchase_document(sb,invoice)
        except Exception:
            st.error("Fatura ayrıntısı açılamadı.")
    else:
        st.info("Fatura bulunamadı.")
    st.divider()
    barcode=normalized_barcode(st.text_input("Ürün alış geçmişi için barkod",key="purchase_history_barcode"))
    if barcode:
        try:
            lines=sb.table(PURCHASE_LINES).select("product_name,barcode,quantity,unit_gross,vat,gross_total,cost_after,koza_purchase_invoices(supplier,invoice_no,invoice_date,created_at)").eq("barcode",barcode).limit(200).execute().data
            records=[]
            for line in lines:
                inv=line.get("koza_purchase_invoices") or {}
                records.append({"Tarih":inv.get("invoice_date"),"Tedarikçi":inv.get("supplier"),
                    "Fatura No":inv.get("invoice_no"),"Ürün Adı":line["product_name"],"Adet":line["quantity"],
                    "Birim Alış (KDV Dahil)":line["unit_gross"],"KDV (%)":line["vat"],
                    "Sonraki Ortalama Maliyet":line["cost_after"]})
            if records:
                st.dataframe(pd.DataFrame(records).sort_values("Tarih",ascending=False),hide_index=True,use_container_width=True)
            else:
                st.info("Bu barkod için alış kaydı bulunamadı.")
        except Exception:
            st.error("Ürün alış geçmişi açılamadı.")


def purchase_page(sb, rows):
    st.subheader("Mal Alımı / Faturalı Stok Girişi")
    st.caption("Tüm alış fiyatları KDV dahildir. Mal alımı merkez stoku artırır; pazaryerlerine veri göndermez.")
    if st.session_state.get("purchase_notice"):
        st.success(st.session_state.pop("purchase_notice"))
    if st.session_state.pop("purchase_open_history",False):
        st.session_state["purchase_mode"]="Alış Geçmişi"
    mode=st.radio("Mal Alımı",["Yeni Fatura","Alış Geçmişi"],horizontal=True,key="purchase_mode")
    if mode=="Alış Geçmişi":
        purchase_history(sb)
        return
    if st.session_state.get("purchase_pending"):
        st.warning("Önceki fatura kaydının sonucu doğrulanamadı. Aynı kayıt güvenli biçimde yeniden doğrulanabilir.")
        if st.button("Fatura kaydını doğrula / tekrar dene",key="purchase_retry"):
            purchase_submit(sb)
        return
    if "purchase_draft_id" not in st.session_state:
        st.session_state["purchase_draft_id"]=str(uuid.uuid4())
        st.session_state["purchase_draft"]=[]
    draft_id=st.session_state["purchase_draft_id"]
    lines=st.session_state["purchase_draft"]
    st.markdown("#### Fatura bilgileri")
    a,b,c=st.columns(3)
    supplier=a.text_input("Tedarikçi (örn. Migros, Özdilek)",key="purchase_supplier_"+draft_id,max_chars=200)
    number=b.text_input("Fatura No / Fiş No",key="purchase_number_"+draft_id,max_chars=120)
    date=c.date_input("Fatura tarihi",value=datetime.now(timezone(timedelta(hours=3))).date(),key="purchase_date_"+draft_id,format="DD.MM.YYYY")
    note=st.text_area("Açıklama / Not",key="purchase_note_"+draft_id,max_chars=4000)
    st.markdown("#### Ürün ekle")
    stock_camera_input("purchase")
    barcode=normalized_barcode(st.text_input("Barkodu okut veya yaz",key="purchase_barcode",placeholder="Barkod numarası"))
    matches=[r for r in rows if barcode and normalized_barcode(r.get("barcode"))==barcode]
    if barcode and not matches:
        st.warning("Barkod bulunamadı. Ürün Yönetimi'nden başlangıç stoku 0 olan yeni ürün ekle; ardından bu faturada adetini gir.")
    if matches:
        if len(matches)>1:
            st.warning("Aynı barkod birden fazla SKU'da var. Doğru ürünü seç.")
        item=pick_product(matches,"purchase_item_"+barcode)
        if item:
            st.write(item["name"])
            a,b,c=st.columns(3)
            a.metric("Mevcut Stok",int(item.get("stock") or 0))
            b.metric("Mevcut Alış (KDV Dahil)",purchase_money(item.get("cost") or 0,3))
            c.metric("KDV (%)",format_number(item.get("vat"),2) or "Tanımsız")
            with st.form("purchase_add_"+draft_id+"_"+item["sku"], clear_on_submit=True):
                qty=st.number_input("Alınan adet",min_value=1,max_value=INT_MAX,value=1,step=1)
                unit=st.text_input("Birim alış fiyatı (KDV DAHİL TL)",placeholder="Örnek: 45,90")
                if st.form_submit_button("Faturaya ekle"):
                    try:
                        if len(lines)>=500:
                            raise ValueError("Bir faturada en fazla 500 satır olabilir.")
                        gross=parse_number(unit,"cost")
                        if item.get("vat") is None:
                            raise ValueError("Ürünün KDV oranını Ürün Yönetimi'nden tanımla.")
                        vat=parse_number(item["vat"],"vat")
                        entry={"sku":item["sku"],"barcode":item["barcode"],"name":item["name"],
                               "quantity":int(qty),"unit_gross":format_number(gross,3),"vat":format_number(vat,2)}
                        st.session_state["purchase_draft"]=lines+[entry]
                        st.session_state["purchase_notice"]="Ürün faturaya eklendi. Henüz stok değişmedi."
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
    st.divider()
    st.markdown("#### Faturadaki ürünler")
    if not lines:
        st.info("Henüz fatura satırı eklenmedi.")
        return
    st.dataframe(pd.DataFrame([{"Ürün Adı":l["name"],"Barkod":l["barcode"],"Adet":l["quantity"],
        "Birim Alış (KDV Dahil)":float(l["unit_gross"]),"KDV (%)":float(l["vat"]),
        "Satır Toplamı":float((purchase_decimal(l["unit_gross"])*l["quantity"]).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP))}
        for l in lines]),hide_index=True,use_container_width=True)
    remove=st.selectbox("Kaldırılacak satır",list(range(len(lines))),format_func=lambda i:f"{i+1}. {lines[i]['name']} ({lines[i]['quantity']} adet)",key="purchase_remove_"+draft_id)
    if st.button("Seçili satırı kaldır"):
        st.session_state["purchase_draft"]=[l for i,l in enumerate(lines) if i!=remove]
        st.rerun()
    try:
        preview,total,zero=purchase_preview(lines,rows)
    except ValueError as exc:
        st.error(str(exc))
        return
    a,b=st.columns(2)
    a.metric("Toplam adet",sum(l["quantity"] for l in lines))
    b.metric("Fatura toplamı (KDV dahil)",purchase_money(total))
    st.markdown("#### Kayıt sonrası tahmini stok ve maliyet")
    st.dataframe(pd.DataFrame(preview),hide_index=True,use_container_width=True)
    st.caption("Aynı barkod / SKU farklı fiyatlarla alınırsa adetler birleşir. Ağırlıklı ortalama, kayıt anındaki güncel stokla yeniden hesaplanır. Fatura belgesini kayıt sonrasında Alış Geçmişi'nde ekleyebilirsin.")
    accept_zero=False
    if zero:
        st.warning("Bazı alış fiyatları veya mevcut stok maliyetleri 0 TL. Bunlar gerçekten ücretsiz değilse önce düzelt.")
        accept_zero=st.checkbox("0 TL maliyetlerin doğru olduğunu onaylıyorum.",key="purchase_zero_"+draft_id)
    with st.form("purchase_confirm_"+draft_id):
        confirm=st.checkbox("Fatura bilgilerini, adetleri ve KDV dahil fiyatları kontrol ettim.")
        if st.form_submit_button("Faturayı kaydet ve stoku artır",type="primary"):
            if not confirm or (zero and not accept_zero):
                st.error("Faturayı ve gerekiyorsa sıfır maliyeti onayla.")
            elif not supplier.strip() or not number.strip() or date is None:
                st.error("Tedarikçi, fatura/fiş numarası ve tarih zorunludur.")
            else:
                st.session_state["purchase_pending"]={"p_id":draft_id,"p_supplier":supplier.strip(),
                    "p_invoice_no":number.strip(),"p_invoice_date":date.isoformat(),"p_note":note,
                    "p_lines":[{k:l[k] for k in ("sku","barcode","quantity","unit_gross","vat")} for l in lines],
                    "p_accept_zero":accept_zero}
                purchase_submit(sb)



def product_purchase_rows(sb, sku):
    """Read only: all purchase lines for this exact product SKU."""
    records = []
    offset = 0
    while True:
        page = sb.table(PURCHASE_LINES).select(
            "invoice_id,line_no,quantity,unit_gross,vat,gross_total,cost_after,"
            "koza_purchase_invoices(id,supplier,invoice_no,invoice_date,created_at,document_path,document_name,document_mime)"
        ).eq("sku", sku).order("invoice_id").order("line_no").range(offset, offset + 499).execute().data
        records.extend(page)
        if len(page) < 500:
            break
        offset += 500
    return sorted(records, key=lambda line: (
        (line.get("koza_purchase_invoices") or {}).get("invoice_date") or "",
        (line.get("koza_purchase_invoices") or {}).get("created_at") or "",
        line.get("line_no") or 0
    ), reverse=True)


def product_purchase_history(sb, product):
    sku = product["sku"]
    st.markdown("#### Ürün alış geçmişi")
    cost = product.get("cost")
    st.metric("Güncel ortalama alış maliyeti (KDV dahil)", "Tanımsız" if cost is None else purchase_money(cost, 3))
    try:
        lines = product_purchase_rows(sb, sku)
    except Exception:
        st.warning("Bu ürünün alış geçmişi şu anda yüklenemedi. Ürün ve stok bilgileri etkilenmedi.")
        return
    if not lines:
        st.info("Bu ürün için henüz faturalı mal alımı kaydı yok. Önceden Excel ile aktarılan stokların tedarikçisi burada görünmez.")
        return
    records = []
    invoices = {}
    for line in lines:
        invoice = line.get("koza_purchase_invoices") or {}
        if invoice.get("id"):
            invoices[invoice["id"]] = invoice
        records.append({
            "Alış Tarihi": invoice.get("invoice_date"),
            "Tedarikçi": invoice.get("supplier") or "—",
            "Fatura No": invoice.get("invoice_no") or "—",
            "Alınan Adet": line["quantity"],
            "Birim Alış (KDV Dahil)": float(line["unit_gross"]),
            "KDV (%)": float(line["vat"]),
            "Satır Toplamı (KDV Dahil)": float(line["gross_total"]),
            "Alış Sonrası Ortalama Maliyet": float(line["cost_after"]),
            "Fatura Belgesi": "Var" if invoice.get("document_path") else "Yok"
        })
    latest = records[0]
    st.write("Son alış:", latest["Tedarikçi"], "|", latest["Alış Tarihi"] or "—")
    st.dataframe(pd.DataFrame(records), hide_index=True, use_container_width=True,
                 column_config={
                     "Birim Alış (KDV Dahil)": st.column_config.NumberColumn(format="%.3f TL"),
                     "Satır Toplamı (KDV Dahil)": st.column_config.NumberColumn(format="%.2f TL"),
                     "Alış Sonrası Ortalama Maliyet": st.column_config.NumberColumn(format="%.3f TL")
                 })
    st.caption("Geçmişteki alış fiyatları faturadan gelir. Güncel ortalama maliyet ürün kartındaki son değerdir.")
    docs = {iid: inv for iid, inv in invoices.items() if inv.get("document_path")}
    if not docs:
        st.caption("Bu ürüne ait fatura belgesi henüz eklenmemiş.")
        return
    iid = st.selectbox("Fatura belgesi seç", list(docs),
                       format_func=lambda i: f"{docs[i]['invoice_date']} | {docs[i]['supplier']} | {docs[i]['invoice_no']}",
                       key="product_purchase_invoice_" + sku)
    invoice = docs[iid]
    path = invoice["document_path"]
    st.write("Fatura belgesi:", invoice.get("document_name") or "Fatura")
    # No uploads or writes here; documents are fetched only on demand.
    if st.button("Fatura belgesini hazırla", key="product_purchase_prepare_" + sku + "_" + iid):
        try:
            data = sb.storage.from_(PURCHASE_BUCKET).download(path)
            st.session_state["product_purchase_document_ready"] = (sku, iid, path, data)
        except Exception:
            st.error("Fatura belgesi indirilemedi.")
    ready = st.session_state.get("product_purchase_document_ready")
    if ready and ready[:3] == (sku, iid, path):
        st.download_button("Fatura belgesini indir", ready[3],
                           file_name=invoice.get("document_name") or "fatura",
                           mime=invoice.get("document_mime") or "application/octet-stream",
                           key="product_purchase_download_" + sku + "_" + iid)


def profit_decimal(value, label, max_value="999999999.99", places=2):
    raw = text(value).replace(",", ".")
    try:
        number = Decimal(raw)
        if not number.is_finite() or number < 0 or number > Decimal(max_value) or number != number.quantize(Decimal(1).scaleb(-places)):
            raise ValueError
        return number
    except (InvalidOperation, ValueError):
        raise ValueError(label + " için geçerli, negatif olmayan bir değer girin. Gider yoksa 0 yazın.")


def profit_calculate(cost, price, qty, commission_rate, commission_amount, shipping, packaging, other, target_margin=None):
    """Gross cash contribution estimate; no accounting/tax assumptions."""
    if qty <= 0 or price <= 0 or cost < 0:
        raise ValueError("Satış fiyatı ve adet pozitif, alış maliyeti negatif olmayan değerler olmalı.")
    turnover = (price * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    product_cost = (cost * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if commission_rate is not None:
        commission = (turnover * commission_rate / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        commission = commission_amount
    fixed = shipping + packaging + other
    costs = product_cost + commission + fixed
    remaining = turnover - costs
    margin = remaining / turnover * 100
    break_even = target_price = None
    if commission_rate is not None and commission_rate < 100:
        multiplier = Decimal(1) - commission_rate / 100
        # Round upward so a displayed minimum never understates the estimate.
        # Cent-rounding of commission and product cost is checked on the result.
        from decimal import ROUND_CEILING
        def minimum_price(required_margin):
            factor = multiplier - required_margin / 100
            if factor <= 0:
                return None
            candidate = max(Decimal("0.01"), ((product_cost + fixed) / (qty * factor)).quantize(Decimal("0.01"), rounding=ROUND_CEILING))
            if candidate > Decimal("9999999999.99"):
                return None
            # Re-check the actual rounded commission to avoid an under-target cent.
            # Each step increases sale value; round difference is at most one cent.
            for _ in range(10000):
                revenue = candidate * qty
                fee = (revenue * commission_rate / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if (revenue - product_cost - fixed - fee) * 100 >= required_margin * revenue:
                    return candidate
                candidate += Decimal("0.01")
            return None
        break_even = minimum_price(Decimal(0))
        if target_margin is not None:
            target_price = minimum_price(target_margin)
    return {"turnover":turnover,"product_cost":product_cost,"commission":commission,"shipping":shipping,
            "packaging":packaging,"other":other,"costs":costs,"remaining":remaining,"margin":margin,
            "break_even":break_even,"target_price":target_price}


def profit_vat_part(gross, vat_rate):
    return (gross * vat_rate / (100 + vat_rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def profit_tax_summary(result, product_vat, commission_vat, shipping_vat, packaging_vat, other_vat):
    """Estimate on this sale; not a tax return or statement of tax liability."""
    sale_vat = profit_vat_part(result["turnover"], product_vat)
    expenses = [
        ("Ürün alış maliyeti", "product_cost", product_vat),
        ("Komisyon", "commission", commission_vat),
        ("Kargo", "shipping", shipping_vat),
        ("Paketleme", "packaging", packaging_vat),
        ("Diğer giderler", "other", other_vat),
    ]
    lines = []
    input_vat = Decimal("0")
    for label, key, vat in expenses:
        gross = result[key]
        part = profit_vat_part(gross, vat)
        input_vat += part
        lines.append((label, gross, vat, part, gross - part))
    vat_difference = sale_vat - input_vat
    pre_tax = result["remaining"] - vat_difference
    income_tax = (max(pre_tax, Decimal("0")) * Decimal("0.25")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    after_tax = pre_tax - income_tax
    net_sales = result["turnover"] - sale_vat
    margin = after_tax / net_sales * 100 if net_sales > 0 else Decimal("0")
    return {"sale_vat":sale_vat,"input_vat":input_vat,"vat_difference":vat_difference,
            "pre_tax":pre_tax,"income_tax":income_tax,"after_tax":after_tax,
            "net_sales":net_sales,"margin":margin,"lines":lines}


def profit_tax_target(cost, qty, rate, shipping, packaging, other, rates, target_margin):
    """Minimum estimated gross unit price for a post-tax margin on net sales."""
    from decimal import ROUND_CEILING
    product_vat, commission_vat, shipping_vat, packaging_vat, other_vat = rates
    product_cost = (cost * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    fixed = sum((gross - profit_vat_part(gross, vat) for gross, vat in [
        (product_cost, product_vat), (shipping, shipping_vat), (packaging, packaging_vat), (other, other_vat)
    ]), Decimal(0))
    sales_factor = Decimal(100) / (100 + product_vat)
    fee_factor = rate / (100 + commission_vat)
    factor = sales_factor * (1 - target_margin / 75) - fee_factor
    if factor <= 0:
        return None
    candidate = max(Decimal("0.01"), (fixed/(qty*factor)).quantize(Decimal("0.01"),rounding=ROUND_CEILING))
    # Check actual cent-rounded fees and VAT, not merely the theoretical quotient.
    for _ in range(10000):
        if candidate > Decimal("9999999999.99"):
            return None
        result = profit_calculate(cost,candidate,qty,rate,None,shipping,packaging,other)
        taxes = profit_tax_summary(result,*rates)
        if taxes["after_tax"] * 100 >= target_margin * taxes["net_sales"]:
            return candidate
        candidate += Decimal("0.01")
    return None


def profit_stopaj(taxes, enabled=True):
    # Stopaj is an advance income/corporate tax, not an additional expense.
    stopaj = (taxes["net_sales"] * Decimal("0.01")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if enabled else Decimal("0")
    remaining_tax = max(taxes["income_tax"] - stopaj, Decimal("0"))
    excess = max(stopaj - taxes["income_tax"], Decimal("0"))
    cash_after = taxes["pre_tax"] - stopaj - remaining_tax
    return {"stopaj":stopaj,"remaining_tax":remaining_tax,"excess":excess,"cash_after":cash_after}


def profit_target_amount(cost, qty, rate, amount, shipping, packaging, other, rates, target_unit):
    """Estimated gross unit price for a requested post-tax profit per unit."""
    from decimal import ROUND_CEILING
    product_vat, commission_vat, shipping_vat, packaging_vat, other_vat = rates
    product_cost = (cost * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    fixed = sum((gross-profit_vat_part(gross,vat) for gross,vat in [
        (product_cost,product_vat),(shipping,shipping_vat),
        (packaging,packaging_vat),(other,other_vat)
    ]),Decimal(0))
    if rate is None:
        fixed += amount-profit_vat_part(amount,commission_vat)
    sales_factor=Decimal(100)/(100+product_vat)
    commission_factor=rate/(100+commission_vat) if rate is not None else Decimal(0)
    factor=sales_factor-commission_factor
    if factor<=0:
        return None
    goal=target_unit*qty
    candidate=max(Decimal("0.01"),((fixed+goal/Decimal("0.75"))/(qty*factor)).quantize(Decimal("0.01"),rounding=ROUND_CEILING))
    # Verify cent-rounded commission, expense VAT, sales VAT and estimated tax.
    for _ in range(10000):
        if candidate>Decimal("9999999999.99"):
            return None
        r=profit_calculate(cost,candidate,qty,rate,amount,shipping,packaging,other)
        tax=profit_tax_summary(r,*rates)
        if tax["after_tax"]>=goal:
            return candidate
        candidate+=Decimal("0.01")
    return None


def simple_profit_result(cost, price, qty, rate, amount, product_vat, commission_vat, expenses, withholding=True):
    """Conservative cash reserve: full estimated tax plus withholding separately."""
    cent = Decimal("0.01")
    if qty <= 0 or price <= 0 or cost < 0:
        raise ValueError("Alış maliyeti negatif olamaz; satış fiyatı ve adet pozitif olmalı.")
    gross = (price*qty).quantize(cent, rounding=ROUND_HALF_UP)
    purchase = (cost*qty).quantize(cent, rounding=ROUND_HALF_UP)
    commission = ((gross*rate/100).quantize(cent, rounding=ROUND_HALF_UP) if rate is not None else amount)
    lines = [("Ürün alış maliyeti", purchase, product_vat),("Komisyon",commission,commission_vat),*expenses]
    costs = sum((value for _,value,_ in lines),Decimal(0))
    input_vat = sum((profit_vat_part(value,vat) for _,value,vat in lines),Decimal(0))
    sale_vat = profit_vat_part(gross,product_vat)
    net_sales = gross-sale_vat
    vat_difference = sale_vat-input_vat
    pre_tax = gross-costs-vat_difference
    tax = (max(pre_tax,Decimal(0))*Decimal("0.25")).quantize(cent,rounding=ROUND_HALF_UP)
    stopaj = (net_sales*Decimal("0.01")).quantize(cent,rounding=ROUND_HALF_UP) if withholding else Decimal(0)
    after_tax = pre_tax-tax
    conservative = after_tax-stopaj
    return {"gross":gross,"net_sales":net_sales,"lines":lines,"costs":costs,"sale_vat":sale_vat,
            "input_vat":input_vat,"vat_difference":vat_difference,"pre_tax":pre_tax,
            "tax":tax,"stopaj":stopaj,"after_tax":after_tax,"conservative":conservative,
            "margin":conservative/net_sales*100 if net_sales>0 else Decimal(0)}


def simple_profit_target(cost, qty, rate, amount, product_vat, commission_vat, expenses,
                         withholding=True, goal_unit=None, goal_margin=None):
    """Recommended VAT-inclusive price from the same conservative method."""
    from decimal import ROUND_CEILING
    cent = Decimal("0.01")
    purchase = (cost*qty).quantize(cent,rounding=ROUND_HALF_UP)
    fixed = purchase-profit_vat_part(purchase,product_vat)
    fixed += sum((value-profit_vat_part(value,vat) for _,value,vat in expenses),Decimal(0))
    if rate is None:
        fixed += amount-profit_vat_part(amount,commission_vat)
    sale_factor = Decimal(100)/(100+product_vat)
    commission_factor = rate/(100+commission_vat) if rate is not None else Decimal(0)
    stopaj_factor = sale_factor*Decimal("0.01") if withholding else Decimal(0)
    factor = Decimal("0.75")*(sale_factor-commission_factor)-stopaj_factor
    goal = goal_unit*qty if goal_unit is not None else Decimal(0)
    if goal_margin is not None:
        factor -= sale_factor*goal_margin/100
    if factor <= 0:
        return None
    candidate=max(cent,((fixed*Decimal("0.75")+goal)/(qty*factor)).quantize(cent,rounding=ROUND_CEILING))
    for _ in range(10000):
        if candidate > Decimal("9999999999.99"):
            return None
        result=simple_profit_result(cost,candidate,qty,rate,amount,product_vat,commission_vat,expenses,withholding)
        if result["conservative"]>=goal and (goal_margin is None or result["conservative"]*100>=goal_margin*result["net_sales"]):
            return candidate
        candidate+=cent
    return None


def simple_profit_details(result, product_vat, withholding):
    with st.expander("Hesap ayrıntıları",expanded=False):
        records=[{"İşlem":"KDV dahil satış","Tutar (TL)":float(result["gross"])}]
        records.extend({"İşlem":label,"Tutar (TL)":-float(value)} for label,value,vat in result["lines"])
        records.extend([
            {"İşlem":"KDV farkı","Tutar (TL)":-float(result["vat_difference"])},
            {"İşlem":"KDV hariç vergi öncesi kâr","Tutar (TL)":float(result["pre_tax"])},
            {"İşlem":"Gelir vergisi karşılığı (%25)","Tutar (TL)":-float(result["tax"])},
            {"İşlem":"Vergi sonrası kâr (stopaj ayrıca ayrılmadan)","Tutar (TL)":float(result["after_tax"])},
            {"İşlem":"Pazaryeri stopajı (%1)" if withholding else "Pazaryeri stopajı (kapalı)","Tutar (TL)":-float(result["stopaj"])},
            {"İşlem":"İhtiyatlı net kâr","Tutar (TL)":float(result["conservative"])}
        ])
        st.dataframe(pd.DataFrame(records),hide_index=True,use_container_width=True,
                     column_config={"Tutar (TL)":st.column_config.NumberColumn(format="%.2f TL")})
        st.caption(f"KDV hariç satış: {purchase_money(result['net_sales'])} · Satış KDV: {purchase_money(result['sale_vat'])} · Tahmini indirilecek KDV: {purchase_money(result['input_vat'])}")
        st.caption("İhtiyatlı hesapta %25 tahmini gelir vergisi ve %1 stopaj ayrı ayrı ayrılır. Stopaj normalde vergiden mahsup edilebilir; bu sonuç kesin muhasebe kârı değildir. Giderlerin belgeli ve indirime uygun olduğu varsayılır.")


# Trendyol'un 30.12.2026 tarihli duyurusu ve 4 Ocak 2027 desi tarifesi.
TY_CARRIERS = ("Aras", "DHL eCommerce", "Kolay Gelsin", "PTT", "Sürat",
               "Trendyol Express (TEX)", "Yurtiçi", "CEVA", "Horoz")
TY_SHIPPING_START = date(2027, 1, 4)
TY_BAND_CHANGE = date(2027, 2, 1)
TY_SERVICE_CHANGE = date(2027, 2, 1)
# KDV hariç; sıra: Aras, DHL, Kolay Gelsin, PTT, Sürat, TEX, Yurtiçi.
TY_BAREM_EX_VAT = {
    True: (
        ("67.08","74.99","72.91","52.49","70.83","52.49","98.74"),
        ("108.74","116.66","114.58","95.83","112.49","95.83","138.74"),
    ),
    False: (
        ("110.41","118.74","116.66","99.58","114.58","99.58","139.16"),
        ("117.91","126.24","124.16","107.08","122.08","107.08","146.66"),
    ),
}
TY_HEAVY_EX_VAT = {0: "6000", 1: "9499", 2: "5750", 4: "5850", 6: "7280"}
# Her satırın sırası, 0..500 desi. Boş hücre = yayınlanmış tarife yok.
TY_DESI_EX_VAT = """121.88,129.99,127.99,111.86,125.97,111.57,149.74,770.56,717.77
121.88,129.99,127.99,111.86,125.97,111.57,149.74,770.56,717.77
121.88,129.99,127.99,111.86,125.97,111.57,149.74,770.56,717.77
138.14,146.99,143.99,134.33,139.56,134.37,165.70,770.56,717.77
150.57,164.99,159.99,141.67,152.60,146.49,169.25,770.56,717.77
161.45,182.99,175.99,148.23,160.48,155.55,196.44,770.56,717.77
175.89,197.99,189.99,161.62,170.79,167.33,210.87,770.56,717.77
186.55,209.99,204.99,172.55,182.38,178.30,238.49,770.56,717.77
199.01,222.99,219.99,184.51,193.81,190.24,247.66,770.56,717.77
210.43,235.99,234.99,199.83,205.40,201.85,263.01,770.56,717.77
225.00,248.99,249.99,225.82,217.00,219.47,274.65,770.56,717.77
237.14,259.99,262.99,236.79,228.74,231.19,292.43,770.56,717.77
245.87,272.99,275.99,248.53,241.67,240.57,310.81,770.56,717.77
257.02,285.99,288.99,260.30,251.38,251.46,320.65,770.56,717.77
266.94,298.99,301.99,272.07,257.53,261.54,345.75,770.56,717.77
276.78,317.99,314.99,283.78,266.89,271.55,364.20,770.56,717.77
292.30,343.99,327.99,295.52,275.91,285.88,374.63,770.56,717.77
307.73,364.99,340.99,307.28,290.56,299.88,395.46,770.56,717.77
323.25,389.99,353.99,319.02,305.21,312.47,415.07,770.56,717.77
338.71,410.99,366.99,330.79,319.69,325.04,423.68,770.56,717.77
345.36,434.99,379.99,342.54,334.33,335.62,432.81,770.56,717.77
362.78,470.99,392.99,367.02,354.91,355.71,464.50,770.56,717.77
378.66,498.99,405.99,379.31,368.75,370.18,478.82,770.56,717.77
394.52,533.99,418.99,391.59,382.25,383.30,496.91,770.56,717.77
408.61,568.99,431.99,403.86,395.92,395.73,506.85,770.56,717.77
422.65,603.99,444.99,416.16,409.41,408.18,541.06,770.56,717.77
442.31,639.99,457.99,428.47,422.57,421.88,591.54,770.56,717.77
460.24,674.99,470.99,440.74,435.72,435.17,619.54,770.56,717.77
476.30,709.99,483.99,453.02,448.88,448.04,647.57,770.56,717.77
494.69,744.99,496.99,465.31,462.02,461.44,670.02,770.56,717.77
508.73,779.99,509.99,477.58,475.17,473.79,676.87,770.56,717.77
524.87,826.98,523.99,936.36,586.80,530.30,696.92,778.96,717.77
541.01,873.97,537.99,958.94,603.76,546.28,716.97,787.55,717.77
557.15,920.96,551.99,981.53,620.91,562.31,737.02,796.16,717.77
573.29,967.95,565.99,1004.11,637.88,578.30,757.07,804.99,717.77
589.43,1014.94,579.99,1026.67,655.03,594.34,777.12,813.77,717.77
605.57,1061.93,593.99,1049.27,672.00,610.33,797.17,822.84,717.77
621.71,1108.92,607.99,1071.82,689.15,626.36,817.22,831.79,717.77
637.85,1155.91,621.99,1094.42,706.30,642.40,837.27,840.89,717.77
653.99,1202.90,635.99,1116.99,723.26,658.38,857.32,850.24,717.77
670.13,1249.89,649.99,1139.57,748.45,676.22,877.37,859.64,717.77
686.27,1296.88,663.99,1162.13,765.60,692.25,897.42,868.11,717.77
702.41,1343.87,677.99,1184.73,782.93,708.33,917.47,876.93,717.77
718.55,1390.86,691.99,1207.30,800.08,724.35,937.52,885.76,717.77
734.69,1437.85,705.99,1229.88,817.40,740.42,957.57,894.47,717.77
750.83,1484.84,719.99,1252.45,834.73,756.50,977.62,903.55,717.77
766.97,1531.83,733.99,1275.03,851.87,772.53,997.67,958.09,725.12
783.11,1578.82,747.99,1297.61,869.21,788.60,1017.72,967.80,740.89
799.25,1625.81,761.99,1320.19,886.36,804.63,1037.77,977.39,756.64
815.39,1672.80,775.99,1342.76,903.68,820.71,1057.82,987.20,772.41
831.53,1719.79,789.99,1365.35,921.00,836.77,1077.87,997.08,788.17
847.67,1766.78,803.99,1387.91,938.15,852.80,1097.92,1064.73,803.94
863.81,1813.77,817.99,1410.50,955.49,868.87,1117.97,1075.35,819.70
879.95,1860.76,831.99,1433.07,972.64,884.91,1138.02,1086.06,835.46
896.09,1907.75,845.99,1455.65,989.96,900.98,1158.07,1096.94,851.23
912.23,1954.74,859.99,1478.22,1007.28,917.05,1178.12,1107.32,866.98
928.37,2001.73,873.99,1500.81,1024.43,933.09,1198.17,1112.75,882.75
944.51,2048.72,887.99,1523.38,1041.77,949.16,1218.22,1116.23,898.52
960.65,2095.71,901.99,1545.96,1058.92,965.19,1238.27,1119.55,914.28
976.79,2142.70,915.99,1568.54,1076.24,981.25,1258.32,1121.76,930.04
992.93,2189.69,929.99,1591.12,1093.56,997.33,1278.37,1122.27,945.80
1009.07,2236.68,943.99,1613.69,1110.71,1013.36,1298.42,1155.19,961.57
1025.21,2283.67,957.99,1636.28,1128.03,1029.43,1318.47,1156.75,977.34
1041.35,2330.66,971.99,1658.84,1145.18,1045.47,1338.52,1158.33,993.09
1057.49,2377.65,985.99,1681.43,1162.52,1061.54,1358.57,1161.63,1008.86
1073.63,2424.64,999.99,1703.99,1179.84,1077.60,1378.62,1162.23,1024.62
1089.77,2471.63,1013.99,1726.58,1196.99,1093.64,1398.67,1180.07,1040.39
1105.91,2518.62,1027.99,1749.15,1214.31,1109.71,1418.72,1197.98,1056.15
1122.05,2565.61,1041.99,1771.73,1231.46,1125.74,1438.77,1215.83,1071.91
1138.19,2612.60,1055.99,1794.30,1248.79,1141.81,1458.82,1233.74,1087.68
1154.33,2659.59,1069.99,1816.89,1266.12,1157.89,1478.87,1251.58,1103.45
1170.47,2706.58,1083.99,1839.46,1283.27,1173.92,1498.92,1269.49,1119.20
1186.61,2753.57,1097.99,1862.04,1300.59,1189.98,1518.97,1287.34,1134.97
1202.75,2800.56,1111.99,1884.62,1317.74,1206.02,1539.02,1305.24,1150.73
1218.89,2847.55,1125.99,1907.20,1335.07,1222.09,1559.07,1323.21,1166.49
1235.03,2894.54,1139.99,1929.77,1352.40,1238.16,1579.12,1341.00,1182.26
1251.17,2941.53,1153.99,1952.37,1369.54,1254.19,1599.17,1358.97,1198.02
1267.31,2988.52,1167.99,1974.92,1386.87,1270.27,1619.22,1376.75,1213.79
1283.45,3035.51,1181.99,1997.51,1404.01,1286.29,1639.27,1394.72,1229.54
1299.59,3082.50,1195.99,2020.07,1421.35,1302.37,1659.32,1412.51,1245.31
1315.73,3129.49,1209.99,2042.66,1438.67,1318.49,1679.37,1430.47,1261.08
1331.87,3176.48,1223.99,2065.23,1455.69,1334.44,1699.42,1448.26,1276.84
1348.01,3223.47,1237.99,2087.81,1473.14,1350.54,1719.47,1466.23,1292.60
1364.15,3270.46,1251.99,2110.39,1490.30,1366.58,1739.52,1484.01,1308.36
1380.29,3317.45,1265.99,2132.97,1507.62,1382.65,1759.57,1501.98,1324.13
1396.43,3364.44,1279.99,2155.54,1524.95,1398.72,1779.62,1519.77,1339.90
1412.57,3411.43,1293.99,2178.12,1542.10,1414.75,1799.67,1537.74,1355.65
1428.71,3458.42,1307.99,2200.70,1559.42,1430.81,1819.72,1555.52,1371.42
1444.85,3505.41,1321.99,2223.29,1576.57,1446.85,1839.77,1573.49,1387.18
1460.99,3552.40,1335.99,2245.85,1593.89,1462.92,1859.82,1591.40,1402.94
1477.13,3599.39,1349.99,2268.45,1611.23,1478.99,1879.87,1609.24,1418.71
1493.27,3646.38,1363.99,2291.00,1628.38,1495.03,1899.92,1627.15,1434.47
1509.41,3693.37,1377.99,2313.60,1645.70,1511.10,1919.97,1645.00,1450.24
1525.55,3740.36,1391.99,2336.15,1662.85,1527.13,1940.02,1662.89,1465.99
1541.69,3787.35,1405.99,2358.75,1686.88,1544.71,1960.07,1680.68,1481.76
1557.83,3834.34,1419.99,2381.31,1697.51,1559.28,1980.12,1698.65,1497.53
1573.97,3881.33,1433.99,2403.89,1714.66,1575.30,2000.17,1716.43,1513.29
1590.11,3928.32,1447.99,2426.48,1731.98,1591.37,2020.22,1734.40,1529.05
1606.25,3975.31,1461.99,2449.06,1749.13,1607.41,2040.27,1752.19,1544.82
1622.39,4022.30,1475.99,2471.62,1766.45,1623.48,2060.32,1762.84,1560.58
1638.53,4069.29,1489.99,2494.21,1783.79,1639.55,2080.37,1764.50,1576.35
1654.67,4116.28,1503.99,,1802.12,,2100.42,1766.23,1592.10
1670.81,4163.27,1517.99,,1820.45,,2120.47,1783.62,1607.87
1686.95,4210.26,1531.99,,1838.78,,2140.52,1801.19,1623.64
1703.09,4257.25,1545.99,,1857.11,,2160.57,1818.74,1639.40
1719.23,4304.24,1559.99,,1875.44,,2180.62,1836.16,1655.16
1735.37,4351.23,1573.99,,1893.77,,2200.67,1853.70,1670.92
1751.51,4398.22,1587.99,,1912.10,,2220.72,1871.13,1686.69
1767.65,4445.21,1601.99,,1930.43,,2240.77,1888.67,1702.45
1783.79,4492.20,1615.99,,1948.76,,2260.82,1906.09,1718.21
1799.93,4539.19,1629.99,,1967.09,,2280.87,1923.64,1733.98
1816.07,4586.18,1643.99,,1985.42,,2300.92,1941.06,1749.74
1832.21,4633.17,1657.99,,2003.75,,2320.97,1958.60,1765.50
1848.35,4680.16,1671.99,,2022.08,,2341.02,1976.02,1781.27
1864.49,4727.15,1685.99,,2040.41,,2361.07,1993.54,1797.03
1880.63,4774.14,1699.99,,2058.74,,2381.12,2011.00,1812.80
1896.77,4821.13,1713.99,,2077.07,,2401.17,2028.51,1828.55
1912.91,4868.12,1727.99,,2095.40,,2421.22,2045.97,1844.32
1929.05,4915.11,1741.99,,2113.73,,2441.27,2063.48,1860.09
1945.19,4962.10,1755.99,,2132.06,,2461.32,2081.02,1875.85
1961.33,5009.09,1769.99,,2150.39,,2481.37,2098.45,1891.61
1977.47,5056.08,1783.99,,2168.72,,2501.42,2115.99,1907.37
1993.61,5103.07,1797.99,,2187.05,,2521.47,2133.41,1923.14
2009.75,5150.06,1811.99,,2205.38,,2541.52,2150.96,1938.91
2025.89,5197.05,1825.99,,2223.71,,2561.57,2168.38,1954.66
2042.03,5244.04,1839.99,,2242.04,,2581.62,2185.92,1970.43
2058.17,5291.03,1853.99,,2260.37,,2601.67,2203.35,1986.20
2074.31,5338.02,1867.99,,2278.70,,2621.72,2220.89,2001.95
2090.45,5385.01,1881.99,,2297.03,,2641.77,2238.31,2017.72
2106.59,5432.00,1895.99,,2315.36,,2661.82,2255.86,2033.48
2122.73,5478.99,1909.99,,2333.69,,2681.87,2273.29,2049.25
2138.87,5525.98,1923.99,,2352.02,,2701.92,2290.83,2065.01
2155.01,5572.97,1937.99,,2370.35,,2721.97,2308.25,2080.77
2171.15,5619.96,1951.99,,2388.68,,2742.02,2325.80,2096.54
2187.29,5666.95,1965.99,,2407.01,,2762.07,2343.31,2112.30
2203.43,5713.94,1979.99,,2425.34,,2782.12,2360.76,2128.06
2219.57,5760.93,1993.99,,2443.67,,2802.17,2378.28,2143.83
2235.71,5807.92,2007.99,,2462.00,,2822.22,2395.73,2159.59
2251.85,5854.91,2021.99,,2480.33,,2842.27,2413.24,2175.36
2267.99,5901.90,2035.99,,2498.66,,2862.32,2430.70,2191.11
2284.13,5948.89,2049.99,,2516.99,,2882.37,2448.21,2206.88
2300.27,5995.88,2063.99,,2535.32,,2902.42,2465.66,2222.65
2316.41,6042.87,2077.99,,2553.65,,2922.47,2483.18,2238.40
2332.55,6089.86,2091.99,,2571.98,,2942.52,2500.63,2254.17
2348.69,6136.85,2105.99,,2590.31,,2962.57,2518.14,2269.93
2364.83,6183.84,2119.99,,2608.64,,2982.62,2535.63,2285.70
2380.97,6230.83,2133.99,,2626.97,,3002.67,2553.12,2301.46
2397.11,6277.82,2147.99,,2645.30,,3022.72,2570.60,2317.22
2413.25,6324.81,2161.99,,2663.63,,3042.77,2588.08,2332.99
2429.39,6371.80,2175.99,,2681.96,,3062.82,2605.66,2348.76
2445.53,6418.79,2189.99,,2700.29,,3082.87,2623.05,2364.51
2461.67,6465.78,2203.99,,2718.62,,3102.92,2649.10,2380.28
2477.81,6512.77,2217.99,,2736.95,,3122.97,2666.64,2396.04
2493.95,6559.76,2231.99,,2755.28,,3143.02,2684.19,2411.81
2510.09,6606.75,2245.99,,2773.61,,3163.07,2701.73,2427.57
2526.23,6653.74,2259.99,,2791.94,,3183.12,2719.27,2443.33
2542.37,6700.73,2273.99,,2810.27,,3203.17,2736.82,2459.10
2558.51,6747.72,2287.99,,2828.60,,3223.22,2754.36,2474.86
2574.65,6794.71,2301.99,,2846.93,,3243.27,2771.90,2490.62
2590.79,6841.70,2315.99,,2865.26,,3263.32,2789.45,2506.39
2606.93,6888.69,2329.99,,2883.59,,3283.37,2806.99,2522.15
2623.07,6935.68,2343.99,,2901.92,,3303.42,2824.54,2537.91
2639.21,6982.67,2357.99,,2920.25,,3323.47,2842.08,2553.67
2655.35,7029.66,2371.99,,2938.58,,3343.52,2859.62,2569.44
2671.49,7076.65,2385.99,,2956.91,,3363.57,2877.17,2585.21
2687.63,7123.64,2399.99,,2975.24,,3383.62,2894.71,2600.96
2703.77,7170.63,2413.99,,2993.57,,3403.67,2912.25,2616.73
2719.91,7217.62,2427.99,,3011.90,,3423.72,2929.80,2632.49
2736.05,7264.61,2441.99,,3030.23,,3443.77,2947.34,2648.26
2752.19,7311.60,2455.99,,3048.56,,3463.82,2964.89,2664.02
2768.33,7358.59,2469.99,,3066.89,,3483.87,2982.43,2679.78
2784.47,7405.58,2483.99,,3085.22,,3503.92,2999.97,2695.55
2800.61,7452.57,2497.99,,3103.55,,3523.97,3017.52,2711.31
2816.75,7499.56,2511.99,,3121.88,,3544.02,3035.06,2727.07
2832.89,7546.55,2525.99,,3140.21,,3564.07,3052.60,2742.84
2849.03,7593.54,2539.99,,3158.54,,3584.12,3070.15,2758.60
2865.17,7640.53,2553.99,,3176.87,,3604.17,3087.69,2774.37
2881.31,7687.52,2567.99,,3195.20,,3624.22,3105.23,2790.13
2897.45,7734.51,2581.99,,3213.53,,3644.27,3122.78,2805.89
2913.59,7781.50,2595.99,,3231.86,,3664.32,3140.32,2821.66
2929.73,7828.49,2609.99,,3250.19,,3684.37,3157.87,2837.41
2945.87,7875.48,2623.99,,3268.52,,3704.42,3175.41,2853.18
2962.01,7922.47,2637.99,,3286.85,,3724.47,3192.95,2868.95
2978.15,7969.46,2651.99,,3305.18,,3744.52,3210.50,2884.71
2994.29,8016.45,2665.99,,3323.51,,3764.57,3228.04,2900.47
3010.43,8063.44,2679.99,,3341.84,,3784.62,3245.58,2916.23
3026.57,8110.43,2693.99,,3360.17,,3804.67,3263.13,2932.00
3042.71,8157.42,2707.99,,3378.50,,3824.72,3280.67,2947.77
3058.85,8204.41,2721.99,,3396.83,,3844.77,3298.22,2963.52
3074.99,8251.40,2735.99,,3415.16,,3864.82,3315.76,2979.29
3091.13,8298.39,2749.99,,3433.49,,3884.87,3333.30,2995.05
3107.27,8345.38,2763.99,,3451.82,,3904.92,3350.85,3010.82
3123.41,8392.37,2777.99,,3470.15,,3924.97,3368.39,3026.58
3139.55,8439.36,2791.99,,3488.48,,3945.02,3385.93,3042.34
3155.69,8486.35,2805.99,,3506.81,,3965.07,3403.48,3058.11
3171.83,8533.34,2819.99,,3525.14,,3985.12,3421.02,3073.86
3187.97,8580.33,2833.99,,3543.47,,4005.17,3438.57,3089.63
3204.11,8627.32,2847.99,,3561.80,,4025.22,3456.11,3105.40
3220.25,8674.31,2861.99,,3580.13,,4045.27,3473.65,3121.16
3236.39,8721.30,2875.99,,3598.46,,4065.32,3491.20,3136.92
3252.53,8768.29,2889.99,,3616.79,,4085.37,3508.74,3152.68
3268.67,8815.28,2903.99,,3635.12,,4105.42,3526.28,3168.45
3284.81,8862.27,2917.99,,3653.45,,4125.47,3543.83,3184.22
3300.95,8909.26,2931.99,,3671.78,,4145.52,3561.37,3199.97
3317.09,8956.25,2945.99,,3690.11,,4165.57,3578.91,3215.74
3333.23,9003.24,2959.99,,3708.44,,4185.62,3596.46,3231.51
3349.37,9050.23,2973.99,,3726.77,,4205.67,3614.00,3247.27
3365.51,9097.22,2987.99,,3745.10,,4225.72,3631.55,3263.03
3381.65,9144.21,3001.99,,3763.43,,4245.77,3649.09,3278.79
3397.79,9191.20,3015.99,,3781.76,,4265.82,3666.63,3294.56
3413.93,9238.19,3029.99,,3800.09,,4285.87,3684.18,3310.33
3430.07,9285.18,3043.99,,3818.42,,4305.92,3701.72,3326.08
3446.21,9332.17,3057.99,,3836.75,,4325.97,3719.26,3341.85
3462.35,9379.16,3071.99,,3855.08,,4346.02,3736.81,3357.61
3478.49,9426.15,3085.99,,3873.41,,4366.07,3754.35,3373.37
3494.63,9473.14,3099.99,,3891.74,,4386.12,3771.90,3389.14
3510.77,9520.13,3113.99,,3910.07,,4406.17,3789.44,3404.90
3526.91,9567.12,3127.99,,3928.40,,4426.22,3806.98,3420.67
3543.05,9614.11,3141.99,,3946.73,,4446.27,3824.53,3436.42
3559.19,9661.10,3155.99,,3965.06,,4466.32,3842.07,3452.19
3575.33,9708.09,3169.99,,3983.39,,4486.37,3859.61,3467.96
3591.47,9755.08,3183.99,,4001.72,,4506.42,3877.16,3483.72
3607.61,9802.07,3197.99,,4020.05,,4526.47,3894.70,3499.48
3623.75,9849.06,3211.99,,4038.38,,4546.52,3912.25,3515.24
3639.89,9896.05,3225.99,,4056.71,,4566.57,3929.79,3531.01
3656.03,9943.04,3239.99,,4075.04,,4586.62,3947.33,3546.78
3672.17,9990.03,3253.99,,4093.37,,4606.67,3964.88,3562.53
3688.31,10037.02,3267.99,,4111.70,,4626.72,3982.42,3578.30
3704.45,10084.01,3281.99,,4130.03,,4646.77,3999.96,3594.06
3720.59,10131.00,3295.99,,4148.36,,4666.82,4017.51,3609.83
3736.73,10177.99,3309.99,,4166.69,,4686.87,4035.05,3625.59
3752.87,10224.98,3323.99,,4185.02,,4706.92,4052.59,3641.35
3769.01,10271.97,3337.99,,4203.35,,4726.97,4070.14,3657.12
3785.15,10318.96,3351.99,,4221.68,,4747.02,4087.68,3672.88
3801.29,10365.95,3365.99,,4240.01,,4767.07,4105.23,3688.64
3817.43,10412.94,3379.99,,4258.34,,4787.12,4122.77,3704.41
3833.57,10459.93,3393.99,,4276.67,,4807.17,4140.31,3720.17
3849.71,10506.92,3407.99,,4295.00,,4827.22,4157.86,3735.93
3865.85,10553.91,3421.99,,4313.33,,4847.27,4175.40,3751.70
3881.99,10600.90,3435.99,,4331.66,,4867.32,4192.94,3767.46
3898.13,10647.89,3449.99,,4349.99,,4887.37,4210.49,3783.23
3914.27,10694.88,3463.99,,4368.32,,4907.42,4228.03,3798.98
3930.41,10741.87,3477.99,,4386.65,,4927.47,4245.58,3814.75
3946.55,10788.86,3491.99,,4404.98,,4947.52,4263.12,3830.52
3962.69,10835.85,3505.99,,4423.31,,4967.57,4280.66,3846.28
3978.83,10882.84,3519.99,,4441.64,,4987.62,4298.21,3862.04
3994.97,10929.83,3533.99,,4459.97,,5007.67,4315.75,3877.80
4011.11,10976.82,3547.99,,4478.30,,5027.72,4333.29,3893.57
4027.25,11023.81,3561.99,,4496.63,,5047.77,4350.84,3909.33
4043.39,11070.80,3575.99,,4514.96,,5067.82,4368.38,3925.09
4059.53,11117.79,3589.99,,4533.29,,5087.87,4385.93,3940.86
4075.67,11164.78,3603.99,,4551.62,,5107.92,4403.47,3956.62
4091.81,11211.77,3617.99,,4569.95,,5127.97,4421.01,3972.38
4107.95,11258.76,3631.99,,4588.28,,5148.02,4438.56,3988.15
4124.09,11305.75,3645.99,,4606.61,,5168.07,4456.10,4003.91
4140.23,11352.74,3659.99,,4624.94,,5188.12,4473.64,4019.68
4156.37,11399.73,3673.99,,4643.27,,5208.17,4491.19,4035.43
4172.51,11446.72,3687.99,,4661.60,,5228.22,4508.73,4051.20
4188.65,11493.71,3701.99,,4679.93,,5248.27,4526.27,4066.97
4204.79,11540.70,3715.99,,4698.26,,5268.32,4543.82,4082.73
4220.93,11587.69,3729.99,,4716.59,,5288.37,4561.36,4098.49
4237.07,11634.68,3743.99,,4734.92,,5308.42,4578.91,4114.26
4253.21,11681.67,3757.99,,4753.25,,5328.47,4596.45,4130.02
4269.35,11728.66,3771.99,,4771.58,,5348.52,4613.99,4145.79
4285.49,11775.65,3785.99,,4789.91,,5368.57,4631.54,4161.54
4301.63,11822.64,3799.99,,4808.24,,5388.62,4649.08,4177.31
4317.77,11869.63,3813.99,,4826.57,,5408.67,4666.62,4193.08
4333.91,11916.62,3827.99,,4844.90,,5428.72,4684.17,4208.83
4350.05,11963.61,3841.99,,4863.23,,5448.77,4701.71,4224.60
4366.19,12010.60,3855.99,,4881.56,,5468.82,4719.26,4240.36
4382.33,12057.59,3869.99,,4899.89,,5488.87,4736.80,4256.13
4398.47,12104.58,3883.99,,4918.22,,5508.92,4754.34,4271.89
4414.61,12151.57,3897.99,,4936.55,,5528.97,4771.89,4287.65
4430.75,12198.56,3911.99,,4954.88,,5549.02,4789.43,4303.42
4446.89,12245.55,3925.99,,4973.21,,5569.07,4806.97,4319.18
4463.03,12292.54,3939.99,,4991.54,,5589.12,4824.52,4334.94
4479.17,12339.53,3953.99,,5009.87,,5609.17,4842.06,4350.71
4495.31,12386.52,3967.99,,5028.20,,5629.22,4859.60,4366.47
4511.45,12433.51,3981.99,,5046.53,,5649.27,4877.15,4382.24
4527.59,12480.50,3995.99,,5064.86,,5669.32,4894.69,4397.99
4543.73,12527.49,4009.99,,5083.19,,5689.37,4912.24,4413.76
4559.87,12574.48,4023.99,,5101.52,,5709.42,4929.78,4429.53
4576.01,12621.47,4037.99,,5119.85,,5729.47,4947.32,4445.29
4592.15,12668.46,4051.99,,5138.18,,5749.52,4964.87,4461.05
4608.29,12715.45,4065.99,,5156.51,,5769.57,4982.41,4476.81
4624.43,12762.44,4079.99,,5174.84,,5789.62,4999.95,4492.58
4640.57,12809.43,4093.99,,5193.17,,5809.67,5017.50,4508.34
4656.71,12856.42,4107.99,,5211.50,,5829.72,5035.04,4524.10
4672.85,12903.41,4121.99,,5229.83,,5849.77,5052.59,4539.87
4688.99,12950.40,4135.99,,5248.16,,5869.82,5070.13,4555.64
4705.13,12997.39,4149.99,,5266.49,,5889.87,5087.67,4571.39
4721.27,13044.38,4163.99,,5284.82,,5909.92,5105.22,4587.16
4737.41,13091.37,4177.99,,5303.15,,5929.97,5122.76,4602.92
4753.55,13138.36,4191.99,,5321.48,,5950.02,5140.30,4618.69
4769.69,13185.35,4205.99,,5339.81,,5970.07,5157.85,4634.45
4785.83,13232.34,4219.99,,5358.14,,5990.12,5175.39,4650.21
4801.97,13279.33,4233.99,,5376.47,,6010.17,5192.94,4665.98
4818.11,13326.32,4247.99,,5394.80,,6030.22,5210.48,4681.74
4834.25,13373.31,4261.99,,5413.13,,6050.27,5228.02,4697.50
4850.39,13420.30,4275.99,,5431.46,,6070.32,5245.57,4713.27
4866.53,13467.29,4289.99,,5449.79,,6090.37,5263.11,4729.03
4882.67,13514.28,4303.99,,5468.12,,6110.42,5280.65,4744.79
4898.81,13561.27,4317.99,,5486.45,,6130.47,5298.20,4760.55
4914.95,13608.26,4331.99,,5504.78,,6150.52,5315.74,4776.32
4931.09,13655.25,4345.99,,5523.11,,6170.57,5333.28,4792.09
4947.23,13702.24,4359.99,,5541.44,,6190.62,5350.83,4807.84
4963.37,13749.23,4373.99,,5559.77,,6210.67,5368.37,4823.61
4979.51,13796.22,4387.99,,5578.10,,6230.72,5385.92,4839.37
4995.65,13843.21,4401.99,,5596.43,,6250.77,5403.46,4855.14
5011.79,13890.20,4415.99,,5614.76,,6270.82,5421.00,4870.90
5027.93,13937.19,4429.99,,5633.09,,6290.87,5438.55,4886.66
5044.07,13984.18,4443.99,,5651.42,,6310.92,5456.09,4902.43
5060.21,14031.17,4457.99,,5669.75,,6330.97,5473.63,4918.20
5076.35,14078.16,4471.99,,5688.08,,6351.02,5491.18,4933.95
5092.49,14125.15,4485.99,,5706.41,,6371.07,5508.72,4949.72
5108.63,14172.14,4499.99,,5724.74,,6391.12,5526.27,4965.48
5124.77,14219.13,4513.99,,5743.07,,6411.17,5543.81,4981.25
5140.91,14266.12,4527.99,,5761.40,,6431.22,5561.35,4997.01
5157.05,14313.11,4541.99,,5779.73,,6451.27,5578.90,5012.77
5173.19,14360.10,4555.99,,5798.06,,6471.32,5596.44,5028.54
5189.33,14407.09,4569.99,,5816.39,,6491.37,5613.98,5044.29
5205.47,14454.08,4583.99,,5834.72,,6511.42,5631.53,5060.06
5221.61,14501.07,4597.99,,5853.05,,6531.47,5649.07,5075.83
5237.75,14548.06,4611.99,,5871.38,,6551.52,5666.62,5091.59
5253.89,14595.05,4625.99,,5889.71,,6571.57,5684.16,5107.35
5270.03,14642.04,4639.99,,5908.04,,6591.62,5701.70,5123.11
5286.17,14689.03,4653.99,,5926.37,,6611.67,5719.25,5138.88
5302.31,14736.02,4667.99,,5944.70,,6631.72,5736.79,5154.65
5318.45,14783.01,4681.99,,5963.03,,6651.77,5754.33,5170.40
5334.59,14830.00,4695.99,,5981.36,,6671.82,5771.88,5186.17
5350.73,14876.99,4709.99,,5999.69,,6691.87,5789.42,5201.93
5366.87,14923.98,4723.99,,6018.02,,6711.92,5806.96,5217.70
5383.01,14970.97,4737.99,,6036.35,,6731.97,5824.51,5233.46
5399.15,15017.96,4751.99,,6054.68,,6752.02,5842.05,5249.22
5415.29,15064.95,4765.99,,6073.01,,6772.07,5859.60,5264.99
5431.43,15111.94,4779.99,,6091.34,,6792.12,5877.14,5280.75
5447.57,15158.93,4793.99,,6109.67,,6812.17,5894.68,5296.51
5463.71,15205.92,4807.99,,6128.00,,6832.22,5912.23,5312.28
5479.85,15252.91,4821.99,,6146.33,,6852.27,5929.77,5328.04
5495.99,15299.90,4835.99,,6164.66,,6872.32,5947.31,5343.80
5512.13,15346.89,4849.99,,6182.99,,6892.37,5964.86,5359.57
5528.27,15393.88,4863.99,,6201.32,,6912.42,5982.40,5375.33
5544.41,15440.87,4877.99,,6219.65,,6932.47,5999.95,5391.10
5560.55,15487.86,4891.99,,6237.98,,6952.52,6017.49,5406.85
5576.69,15534.85,4905.99,,6256.31,,6972.57,6035.03,5422.62
5592.83,15581.84,4919.99,,6274.64,,6992.62,6052.58,5438.39
5608.97,15628.83,4933.99,,6292.97,,7012.67,6070.12,5454.15
5625.11,15675.82,4947.99,,6311.30,,7032.72,6087.66,5469.91
5641.25,15722.81,4961.99,,6329.63,,7052.77,6105.21,5485.67
5657.39,15769.80,4975.99,,6347.96,,7072.82,6122.75,5501.44
5673.53,15816.79,4989.99,,6366.29,,7092.87,6140.30,5517.21
5689.67,15863.78,5003.99,,6384.62,,7112.92,6157.84,5532.96
5705.81,15910.77,5017.99,,6402.95,,7132.97,6175.38,5548.73
5721.95,15957.76,5031.99,,6421.28,,7153.02,6192.93,5564.49
5738.09,16004.75,5045.99,,6439.61,,7173.07,6210.47,5580.25
5754.23,16051.74,5059.99,,6457.94,,7193.12,6228.01,5596.02
5770.37,16098.73,5073.99,,6476.27,,7213.17,6245.56,5611.78
5786.51,16145.72,5087.99,,6494.60,,7233.22,6263.10,5627.55
5802.65,16192.71,5101.99,,6512.93,,7253.27,6280.64,5643.30
5818.79,16239.70,5115.99,,6531.26,,7273.32,6298.19,5659.07
5834.93,16286.69,5129.99,,6549.59,,7293.37,6315.73,5674.84
5851.07,16333.68,5143.99,,6567.92,,7313.42,6333.28,5690.60
5867.21,16380.67,5157.99,,6586.25,,7333.47,6350.82,5706.36
5883.35,16427.66,5171.99,,6604.58,,7353.52,6368.36,5722.12
5899.49,16474.65,5185.99,,6622.91,,7373.57,6385.91,5737.89
5915.63,16521.64,5199.99,,6641.24,,7393.62,6403.45,5753.66
5931.77,16568.63,5213.99,,6659.57,,7413.67,6420.99,5769.41
5947.91,16615.62,5227.99,,6677.90,,7433.72,6438.54,5785.18
5964.05,16662.61,5241.99,,6696.23,,7453.77,6456.08,5800.95
5980.19,16709.60,5255.99,,6714.56,,7473.82,6473.63,5816.71
5996.33,16756.59,5269.99,,6732.89,,7493.87,6491.17,5832.47
6012.47,16803.58,5283.99,,6751.22,,7513.92,6508.71,5848.23
6028.61,16850.57,5297.99,,6769.55,,7533.97,6526.26,5864.00
6044.75,16897.56,5311.99,,6787.88,,7554.02,6543.80,5879.76
6060.89,16944.55,5325.99,,6806.21,,7574.07,6561.34,5895.52
6077.03,16991.54,5339.99,,6824.54,,7594.12,6578.89,5911.29
6093.17,17038.53,5353.99,,6842.87,,7614.17,6596.43,5927.05
6109.31,17085.52,5367.99,,6861.20,,7634.22,6613.97,5942.81
6125.45,17132.51,5381.99,,6879.53,,7654.27,6631.52,5958.58
6141.59,17179.50,5395.99,,6897.86,,7674.32,6649.06,5974.34
6157.73,17226.49,5409.99,,6916.19,,7694.37,6666.61,5990.11
6173.87,17273.48,5423.99,,6934.52,,7714.42,6684.15,6005.86
6190.01,17320.47,5437.99,,6952.85,,7734.47,6701.69,6021.63
6206.15,17367.46,5451.99,,6971.18,,7754.52,6719.24,6037.40
6222.29,17414.45,5465.99,,6989.51,,7774.57,6736.78,6053.16
6238.43,17461.44,5479.99,,7007.84,,7794.62,6754.32,6068.92
6254.57,17508.43,5493.99,,7026.17,,7814.67,6771.87,6084.68
6270.71,17555.42,5507.99,,7044.50,,7834.72,6789.41,6100.45
6286.85,17602.41,5521.99,,7062.83,,7854.77,6806.96,6116.22
6302.99,17649.40,5535.99,,7081.16,,7874.82,6824.50,6131.97
6319.13,17696.39,5549.99,,7099.49,,7894.87,6842.04,6147.74
6335.27,17743.38,5563.99,,7117.82,,7914.92,6859.59,6163.50
6351.41,17790.37,5577.99,,7136.15,,7934.97,6877.13,6179.26
6367.55,17837.36,5591.99,,7154.48,,7955.02,6894.67,6195.03
6383.69,17884.35,5605.99,,7172.81,,7975.07,6912.22,6210.79
6399.83,17931.34,5619.99,,7191.14,,7995.12,6929.76,6226.56
6415.97,17978.33,5633.99,,7209.47,,8015.17,6947.31,6242.32
6432.11,18025.32,5647.99,,7227.80,,8035.22,6964.85,6258.08
6448.25,18072.31,5661.99,,7246.13,,8055.27,6982.39,6273.85
6464.39,18119.30,5675.99,,7264.46,,8075.32,6999.94,6289.61
6480.53,18166.29,5689.99,,7282.79,,8095.37,7017.48,6305.37
6496.67,18213.28,5703.99,,7301.12,,8115.42,7035.02,6321.14
6512.81,18260.27,5717.99,,7319.45,,8135.47,7052.57,6336.90
6528.95,18307.26,5731.99,,7337.78,,8155.52,7070.11,6352.67
6545.09,18354.25,5745.99,,7356.11,,8175.57,7087.65,6368.42
6561.23,18401.24,5759.99,,7374.44,,8195.62,7105.20,6384.19
6577.37,18448.23,5773.99,,7392.77,,8215.67,7122.74,6399.96
6593.51,18495.22,5787.99,,7411.10,,8235.72,7140.29,6415.71
6609.65,18542.21,5801.99,,7429.43,,8255.77,7157.83,6431.48
6625.79,18589.20,5815.99,,7447.76,,8275.82,7175.37,6447.24
6641.93,18636.19,5829.99,,7466.09,,8295.87,7192.92,6463.01
6658.07,18683.18,5843.99,,7484.42,,8315.92,7210.46,6478.77
6674.21,18730.17,5857.99,,7502.75,,8335.97,7228.00,6494.53
6690.35,18777.16,5871.99,,7521.08,,8356.02,7245.55,6510.30
6706.49,18824.15,5885.99,,7539.41,,8376.07,7263.09,6526.06
6722.63,18871.14,5899.99,,7557.74,,8396.12,7280.64,6541.82
6738.77,18918.13,5913.99,,7576.07,,8416.17,7298.18,6557.59
6754.91,18965.12,5927.99,,7594.40,,8436.22,7315.72,6573.35
6771.05,19012.11,5941.99,,7612.73,,8456.27,7333.27,6589.12
6787.19,19059.10,5955.99,,7631.06,,8476.32,7350.81,6604.87
6803.33,19106.09,5969.99,,7649.39,,8496.37,7368.35,6620.64
6819.47,19153.08,5983.99,,7667.72,,8516.42,7385.90,6636.41
6835.61,19200.07,5997.99,,7686.05,,8536.47,7403.44,6652.17
6851.75,19247.06,6011.99,,7704.38,,8556.52,7420.99,6667.93
6867.89,19294.05,6025.99,,7722.71,,8576.57,7438.53,6683.70
6884.03,19341.04,6039.99,,7741.04,,8596.62,7456.07,6699.46
6900.17,19388.03,6053.99,,7759.37,,8616.67,7473.62,6715.22
6916.31,19435.02,6067.99,,7777.70,,8636.72,7491.16,6730.98
6932.45,19482.01,6081.99,,7796.03,,8656.77,7508.70,6746.75
6948.59,19529.00,6095.99,,7814.36,,8676.82,7526.25,6762.52
6964.73,19575.99,6109.99,,7832.69,,8696.87,7543.79,6778.27
6980.87,19622.98,6123.99,,7851.02,,8716.92,7561.33,6794.04
6997.01,19669.97,6137.99,,7869.35,,8736.97,7578.88,6809.80
7013.15,19716.96,6151.99,,7887.68,,8757.02,7596.42,6825.57
7029.29,19763.95,6165.99,,7906.01,,8777.07,7613.97,6841.33
7045.43,19810.94,6179.99,,7924.34,,8797.12,7631.51,6857.09
7061.57,19857.93,6193.99,,7942.67,,8817.17,7649.05,6872.86
7077.71,19904.92,6207.99,,7961.00,,8837.22,7666.60,6888.62
7093.85,19951.91,6221.99,,7979.33,,8857.27,7684.14,6904.38
7109.99,19998.90,6235.99,,7997.66,,8877.32,7701.68,6920.15
7126.13,20045.89,6249.99,,8015.99,,8897.37,7719.23,6935.91
7142.27,20092.88,6263.99,,8034.32,,8917.42,7736.77,6951.68
7158.41,20139.87,6277.99,,8052.65,,8937.47,7754.32,6967.43
7174.55,20186.86,6291.99,,8070.98,,8957.52,7771.86,6983.20
7190.69,20233.85,6305.99,,8089.31,,8977.57,7789.40,6998.97
7206.83,20280.84,6319.99,,8107.64,,8997.62,7806.95,7014.72
7222.97,20327.83,6333.99,,8125.97,,9017.67,7824.49,7030.49
7239.11,20374.82,6347.99,,8144.30,,9037.72,7842.03,7046.25
7255.25,20421.81,6361.99,,8162.63,,9057.77,7859.58,7062.02
7271.39,20468.80,6375.99,,8180.96,,9077.82,7877.12,7077.78
7287.53,20515.79,6389.99,,8199.29,,9097.87,7894.67,7093.54
7303.67,20562.78,6403.99,,8217.62,,9117.92,7912.21,7109.31
7319.81,20609.77,6417.99,,8235.95,,9137.97,7929.75,7125.08
7335.95,20656.76,6431.99,,8254.28,,9158.02,7947.30,7140.83
7352.09,20703.75,6445.99,,8272.61,,9178.07,7964.84,7156.60
7368.23,20750.74,6459.99,,8290.94,,9198.12,7982.38,7172.36
7384.37,20797.73,6473.99,,8309.27,,9218.17,7999.93,7188.13
7400.51,20844.72,6487.99,,8327.60,,9238.22,8017.47,7203.89
7416.65,20891.71,6501.99,,8345.93,,9258.27,8035.01,7219.65
7432.79,20938.70,6515.99,,8364.26,,9278.32,8052.56,7235.42
7448.93,20985.69,6529.99,,8382.59,,9298.37,8070.10,7251.17
7465.07,21032.68,6543.99,,8400.92,,9318.42,8087.65,7266.94
7481.21,21079.67,6557.99,,8419.25,,9338.47,8105.19,7282.71
7497.35,21126.66,6571.99,,8437.58,,9358.52,8122.73,7298.47
7513.49,21173.65,6585.99,,8455.91,,9378.57,8140.28,7314.23
7529.63,21220.64,6599.99,,8474.24,,9398.62,8157.82,7329.99
7545.77,21267.63,6613.99,,8492.57,,9418.67,8175.36,7345.76
7561.91,21314.62,6627.99,,8510.90,,9438.72,8192.91,7361.53
7578.05,21361.61,6641.99,,8529.23,,9458.77,8210.45,7377.28
7594.19,21408.60,6655.99,,8547.56,,9478.82,8228.00,7393.05
7610.33,21455.59,6669.99,,8565.89,,9498.87,8245.54,7408.81
7626.47,21502.58,6683.99,,8584.22,,9518.92,8263.08,7424.58
7642.61,21549.57,6697.99,,8602.55,,9538.97,8280.63,7440.34
7658.75,21596.56,6711.99,,8620.88,,9559.02,8298.17,7456.10
7674.89,21643.55,6725.99,,8639.21,,9579.07,8315.71,7471.87
7691.03,21690.54,6739.99,,8657.54,,9599.12,8333.26,7487.64
7707.17,21737.53,6753.99,,8675.87,,9619.17,8350.80,7503.39
7723.31,21784.52,6767.99,,8694.20,,9639.22,8368.34,7519.16
7739.45,21831.51,6781.99,,8712.53,,9659.27,8385.89,7534.92
7755.59,21878.50,6795.99,,8730.86,,9679.32,8403.43,7550.68
7771.73,21925.49,6809.99,,8749.19,,9699.37,8420.98,7566.45
7787.87,21972.48,6823.99,,8767.52,,9719.42,8438.52,7582.21
7804.01,22019.47,6837.99,,8785.85,,9739.47,8456.06,7597.98
7820.15,22066.46,6851.99,,8804.18,,9759.52,8473.61,7613.73
7836.29,22113.45,6865.99,,8822.51,,9779.57,8491.15,7629.50
7852.43,22160.44,6879.99,,8840.84,,9799.62,8508.69,7645.27
7868.57,22207.43,6893.99,,8859.17,,9819.67,8526.24,7661.03
7884.71,22254.42,6907.99,,8877.50,,9839.72,8543.78,7676.79
7900.85,22301.41,6921.99,,8895.83,,9859.77,8561.33,7692.55
7916.99,22348.40,6935.99,,8914.16,,9879.82,8578.87,7708.32
7933.13,22395.39,6949.99,,8932.49,,9899.87,8596.41,7724.09
7949.27,22442.38,6963.99,,8950.82,,9919.92,8613.96,7739.84
7965.41,22489.37,6977.99,,8969.15,,9939.97,8631.50,7755.61
7981.55,22536.36,6991.99,,8987.48,,9960.02,8649.04,7771.37
7997.69,22583.35,7005.99,,9005.81,,9980.07,8666.59,7787.14
8013.83,22630.34,7019.99,,9024.14,,10000.12,8684.13,7802.90
8029.97,22677.33,7033.99,,9042.47,,10020.17,8701.68,7818.66
8046.11,22724.32,7047.99,,9060.80,,10040.22,8719.22,7834.43
8062.25,22771.31,7061.99,,9079.13,,10060.27,8736.76,7850.18
8078.39,22818.30,7075.99,,9097.46,,10080.32,8754.31,7865.95
8094.53,22865.29,7089.99,,9115.79,,10100.37,8771.85,7881.72""".splitlines()


def ty_vat_included(amount):
    return (Decimal(amount) * Decimal("1.20")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def ty_shipping_bands(carrier, desi, order_date, ship_date, on_time, barem_enabled=True):
    """Return (lower bound, upper bound or None, VAT-included cost, label).
    Order date determines the thresholds; carrying date determines tariff.
    """
    if ship_date < TY_SHIPPING_START:
        raise ValueError("4 Ocak 2027 öncesi kargo tarifesi bu tabloda yok. Manuel hesaplamayı seç.")
    if order_date > ship_date:
        raise ValueError("Kargoya teslim tarihi sipariş tarihinden önce olamaz.")
    if carrier not in TY_CARRIERS or not 0 <= desi <= 500 or int(desi) != desi:
        raise ValueError("Kargo firması ve faturaya esas tam desiyi kontrol et.")
    i = TY_CARRIERS.index(carrier)
    amount = TY_DESI_EX_VAT[int(desi)].split(",")[i]
    if not amount:
        raise ValueError("Bu firma ve desi için tarifede fiyat yok. Manuel hesaplamayı seç.")
    normal = Decimal(amount)
    if desi >= 100 and i in TY_HEAVY_EX_VAT:
        normal += Decimal(TY_HEAVY_EX_VAT[i])
    normal = ty_vat_included(normal)
    if not barem_enabled or desi > 10 or i >= 7:
        return [(Decimal(0), None, normal, "Desi tarifesi")]
    lower, upper = (Decimal(250), Decimal(400)) if order_date >= TY_BAND_CHANGE else (Decimal(200), Decimal(350))
    bands = TY_BAREM_EX_VAT[on_time]
    return [
        (Decimal(0), lower, ty_vat_included(bands[0][i]), "Alt barem"),
        (lower, upper, ty_vat_included(bands[1][i]), "Üst barem"),
        (upper, None, normal, "Desi tarifesi"),
    ]


def ty_service_fee(ship_date, same_day, manual_fee=None):
    if ship_date >= TY_SERVICE_CHANGE:
        return ty_vat_included("4.99" if same_day else "13.99")
    if manual_fee is None:
        raise ValueError("1 Şubat 2027 öncesi platform hizmet bedelini KDV dahil gir.")
    return manual_fee


def ty_band_amount(price, qty, product_vat, net_basis):
    gross = (price * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return gross - profit_vat_part(gross, product_vat) if net_basis else gross


def ty_band_for_price(bands, price, qty, product_vat, net_basis):
    order_amount = ty_band_amount(price, qty, product_vat, net_basis)
    return next(b for b in bands if b[0] <= order_amount and (b[1] is None or order_amount < b[1]))


def ty_minimum_band_price(lower, qty, product_vat, net_basis):
    cent = Decimal("0.01")
    factor = (1 + product_vat / 100) if net_basis else Decimal(1)
    price = max(cent, (lower * factor / qty).quantize(cent, rounding=ROUND_CEILING))
    while price > cent and ty_band_amount(price-cent, qty, product_vat, net_basis) >= lower:
        price -= cent
    while ty_band_amount(price, qty, product_vat, net_basis) < lower:
        price += cent
    return price


def ty_expenses(expenses, shipping, platform):
    return [("Kargo", shipping, Decimal(20)),
            ("Platform hizmet bedeli", platform, Decimal(20)), *expenses]


def ty_profit_result(cost, price, common, bands, platform, net_basis):
    qty, rate, amount, product_vat, commission_vat, expenses, withholding = common
    band = ty_band_for_price(bands, price, qty, product_vat, net_basis)
    result = simple_profit_result(cost, price, qty, rate, amount, product_vat, commission_vat,
                                  ty_expenses(expenses, band[2], platform), withholding)
    return result, band


def ty_profit_target(cost, common, bands, platform, net_basis, goal_unit=None, goal_margin=None):
    """Solve separately for each valid price band; don't freeze current-price shipping."""
    qty, rate, amount, product_vat, commission_vat, expenses, withholding = common
    candidates = []
    for band in bands:
        candidate = simple_profit_target(cost, qty, rate, amount, product_vat, commission_vat,
                                         ty_expenses(expenses, band[2], platform), withholding,
                                         goal_unit=goal_unit, goal_margin=goal_margin)
        if candidate is None:
            continue
        candidate = max(candidate, ty_minimum_band_price(band[0], qty, product_vat, net_basis))
        if candidate > Decimal("9999999999.99"):
            continue
        result, actual = ty_profit_result(cost, candidate, common, bands, platform, net_basis)
        if actual != band:
            continue
        if goal_unit is not None and result["conservative"] < goal_unit * qty:
            continue
        if goal_margin is not None and result["margin"] < goal_margin:
            continue
        candidates.append(candidate)
    return min(candidates) if candidates else None


def ty_fee_caption(band, platform):
    st.caption(f"{band[3]} · Kargo: {purchase_money(band[2])} · Platform: {purchase_money(platform)} (KDV dahil)")


# Hepsiburada: kullanıcının 01.12.2026 tarihli KDV hariç desi PDF'i,
# kendi barem ekranı (0–200 / 200–400, baremde hizmet bedeli yok)
# ve Satıcı Üyelik Sözleşmesi Ek.6 (10,99 TL, binde 8 tahsilat).
HB_CARRIERS=("Aras Kargo","DHL Kargo","HepsiJET","Kolay Gelsin","PTT Kargo","Sürat Kargo",
             "Yurtiçi Kargo","Ceva Tedarik","Ceva Lojistik","HepsiJET XL","Horoz Lojistik")
HB_BAREM_CARRIERS=("HepsiJET","Sürat Kargo")
HB_TARIFF_START=date(2026,12,1)
HB_BAREM_LOW=Decimal("43.99")
HB_BAREM_HIGH=Decimal("75.99")
HB_SERVICE_EXVAT=Decimal("10.99")
HB_COLLECTION_RATE=Decimal("0.008")
HB_FEE_VAT=Decimal(20)
# PDF'den 0..4500 desi: 11 sütunun kuruş değerleri ardışık farklarla sıkıştırılmıştır.
# 0 değeri yayınlanmamış fiyatı temsil eder (HepsiJET 61+ desi).
HB_TARIFF_PACKED=(
    'eNrtnVuSmzAQRf+zFqYKAWqh/W8sAgzGNh5jxg9161SqUpmJ0Jt2c4Xv6WNsKlfXMVa9S38N/3RVbKOvYvC+cq2v+6rrvaur'
    'vm67vpL0a1cF5zv/r642/vxrumb1c9u1y//0jRtaqCvXD3/Voasa57rKNT5VH/y5YCuVk3poM5Vz/VBhTH1q4rlMaFPP3alM'
    'lNTLUFd+GEPwSwf+uXqof6gqzk2Gemyxr3wv59q6qUQ8VTYUio1UTdOtuhXqqf9L912XJiZ2rhp6vNQVu3OxKGEula5pnF91'
    'bZmOehpmO03H0G6UeG7WhWmkYW42LdBQPnXPxbCU88GdZ2SctaFciOkHScNdD3Vq0U/1+bFvY7m6OTcrXqZy/rI6l1rtusti'
    'fu7dWGyoLaTfpm2zXohYtVOZdcHe9Wnpu3U5f+qZm2dlGu6wtL3vLmtsxoE06xqnkk1or0r6ZePNY0nLMez+5rxdumFv9NeD'
    'mWpMVZ5rdOPir9ZurnEo3vt122kl+2W2h4Kh9sPguuvhDLdDuNgOU+OpZFiNJqY76qLcqWlXpwv6blWunsrJVbGuatv6vB9c'
    'm27YqcLuYtS1tFUXVzvCNWnHTiWbizrrabXXt91wt96u9lin60RWdfpTN117WWcq6fvVsH13U+NULvW+9vVqbWqp2jESTKvd'
    'DD+6tCbBD62LG/8KadvJfIGfLvBzeRfadM+1rR9uHX8qHuW6/uaqfBeHWBPn8v1v5WWuvz7VHxu3q36pT+Vdd13ebfU/zc9U'
    'vrvp/zTjjb/sfziVb9t9/Y9z/fFqOm/6M9bv5/qngP9L/+PY9WW8/cP5GZd37n8/fmzcLe/n/rj787/uTz/U30yh9FS+vlP+'
    'znzW/aP5Gfu/1D+ul5PG3+uSLE3Ml7T1dIn8OkvjKOR0ifiNSzZbcXMrY3i7vqTdHMu898YIf6cVvz2WcbnnS/zGWG5WxIfG'
    'PRjMsipzEEjhsNszZ+1qzlJ3Nq4J15urv2gmbCxNt9lKmC8ZP5iuLvGbIed0iW/b2znzV5tyigenm2pKz35pY1mXefDt+DH4'
    'yxX99XQ1Tn4f+s0O8xvL+COhmz6GLzfyvF/mD2m5vnBrLPOqDPtzfYm/vmRZlTmKOu/ut+I3PwhaF0//ea9j58F0pwno9w5F'
    'Tle40HQPrrmJkOl39Y5rpnbcvXb8/dHEPe347aV5Zjz9ZTsPZnq8MZf1fKKd+abZMW9y/Wk9/e5xO+O8zXEmuH7HXD/Rjr+z'
    'D6Z2/J5bx+8ejyzBpr83nvv7bYm1j9tZAs55vz2cNznQzjl4uj3juQoGV/P2YK6nmLN/3jbun/fuN9c9vz6+fy4eDMW9232f'
    'LvPmwnPxIF7EkH3xoFl/Ut+M5/5+O8eQXffCZUawb02n8XTP79HzfhsSmMd7tLmMIXH3ePyS4cTd+21Z2PVU/6Snalf9tDKm'
    'pD9Ohsfy4aofF/r0i2bIb07Xpf6EULentuqUXqanwjGXGRPEsa1u2Kw+zveDpEKu6/vlmnq4RjavmedBhn/dXLNuR27bSU/L'
    'F9e4++2c+9bu7tvv7YSXtRNePp5M562+P2/hXjt7+jaosTvbOY8nPGhna97c83Ow2c6DOTjSzqE17Z6ft9g96Js8bsftuRcO'
    '9O2JdiSLdrbnLfzazl/XZ+8+yDkmhg/dp++IO3LgXmgOjEcOzNsL2qkPzNuemPjmds7jiQfiWzwQe+OBz8YD7WzmVXIgfwt/'
    '/PyRnfnBX+NB+FM7kkU7T87BkZzvXTnFEznf6+fgr2sqKvZO+Pb61Afubfem54WXtfONNZU/tfPSe0FVTJQDMVFHfHtpPHiX'
    'FlBcTJR89k7Onwsvzvm+HhOznzfLcxA+9LygPFf+2jOT8LzwrnnLPiZ+N+cr93nhb7lLMXPgjOXKH42J+nI+NJRcYuI3cj40'
    'FBsxUcvzgo6cryz9INPnBWJiFvHtpbkyGorac7Ov58poKFmcm73+jAUNxbaGcmQOiIlZ6QeqNBTlMTH7fCd86L00fTnfkXel'
    'grFzs/c+M6GhlKuh6Mv5bDwvoKF8I/YGYzmf3ncwLGsoFmKivpyvXA0lt3cwtOydN+XKaChZxLf3vreOhoKGQkzUlPPl9966'
    '8LyQ03ciVWkon//OUDB2bvb67/ahoZjKlb927iw8L7xVj0dDMZUrq3pPVXheMBETtXzPVcp7Xsg+JurL+b6eK6OhoKGgoSjx'
    'ldJy5pqbhqIvvr33zFXQUJTkfDbe3ZdCNZTvfmeo3Jgoxs5c0VDy1g/E2HvraChazs3QUN595irGzlwt+CsbypUz8F0py1/Z'
    'soZiwV8ZDQUNxfqZqw5eQVn+ymgo+Ctb9Jy37C0sxs5c0Q+0fE8cDQUNBQ0Ff2U0FGtnrgV6zlvjM+GvbI/PBLdPrVe/jffW'
    '0VDy9lvHXxkNxQC3z6S/MjERPhMxET4TMdEk4xoNRZm3MIzrchnX+CvDZ8JfGT4T3D74TFriAYzrj+TK+CujoVjk9sG4Nsq4'
    'hs9ETITPREwsQUMpkNuHv7Iyv3XhzNWEvzIaisZzM2JiQXwmPOft6Qd4zttjXOOvjIaCvzKMaw3cPgfP9TXvrQsainYWCTER'
    'PpNZxjX+ymgo+CujoRg8c0VDgc+Uyfsu8Jly9FsXNBTtfCa4fTCuizhzhXENowoNxaaGAp/JhjcQfCY9Z674K2vhHRbD7TPp'
    'r4yGAs8VDQXGNTERf2ViInwmGNffewcDf2U0FDQUNBQ0FPhMunM++Ey5+K3jr5ztvMHtg3FtlnENzxUNBQ0Fbp9Vf2ViInwm'
    'i57z8Jng9qGhoKHAuIZxDc8Vz3nrGgr+yqb4THD74DMdzZXRUOzxXNFQ0FAses7DuDbKuMZfmZiIvzIx8Zvn9YKGgoaSF4sE'
    'DQV/ZTSU/L/niuc8fCbFOR98JivvrcO4RkNBQ4HbB+P6m7xD/JWV5spw+4z6KxMT4TPBuIZxjYaCvzIaCv7KMK5N85mIifb0'
    'AzznC2DWCRoKPFcYVaXyXPFXRkOxyO2zxmciJsJnysS3Fca1lffWlXP7TPoro6HAc0VDgc9ETDTJZ8JzHv0AxjU8VzQUu4xr'
    '/JXRUGBUwWf6+nvr8Jm08A7hM5XMrMNfGcY1/sr5+60LZ67aWSTExAI0FGKien9l837r8Jls+CujoeCvjIaSgy91WYyqwhnX'
    'eM7b4zPhr1yAhoK/MoxrA9w+B89VK+8QDQUNBT4TjGv8lXP2W4fPZMNfGcY1/spoKFp9qdFQCmJco6Eo0A/wV4bPlLs3EHwm'
    'jedm+CujoaChoKGgoQhnrvgrZ+63XiC3z6S/MjHRtrcwjGv1GsqnnhfQUNBQ0FDwV4ZxbZfPhOe8Ub91/JVNMa7RUGBcw7iG'
    '54q/sl0+E9w+e3wmYiL+yoo5xXm8g2HIWxgNBQ0FDQWeKzERf2XLnvPW+Ex4ztvTD+D2wbjOZO+goeTit46/MhoK/srwmbSd'
    'ucJngttn0VsYXRnGdcmMa/yV0VDwV4bbZ5DPREyEz/SGd6XKZdaJsffW0VDU81zh9sG4zsRjAD5TBrkynvMFaCg6/EfhM6Er'
    'w7h+1/dYAv7KlnJluH1G/ZXRUOAzERPhMxETy9BQCuT2OWM8VzSUAs5cP5/zoaFYeW+9QM95837rgoYCnwnGdamMa/yV0VAs'
    'cvvQUIxqKPBciYnwmfCct+qvTEw05a8M47oAPpMYe28dDUXLuRkaSgb6AZ7zRvlM+nI++Ey5vLeOvzIaCv7KMK7RUEzyXM1r'
    'KAXymfCct8dnIibCZ3rDu1JlaSj4K6OhoKGgocC4hnGNvzJ8JvyVYVy/IFfGXxnG9cc9vNBQss2V0VAK0FDwV4bPZIDbB5/p'
    '5e9KBWPPwWX5K6OhoKGgocC4RkPBX9loTLTGZ8JzHj6TOq8wGNc2/JXRUNBQ0FCy5rniOW/vvBF/ZXt8Jrh9BWgoBerKDp6r'
    'Lq8wGNdaeIfB2LkZGkppMbFwPhMxEX9lizEx+3cw0FDQUNBQbDKutZy5oqHk57eOv7IpPhPcPvhM6s5cP/+doWKeF9BQ0FAs'
    'cvvQUIxqKPCZiInwmYiJBvlMcPtgXMO4hueKhqKe7YXnfEF8Jjzn4TN99cwVPpMW3iEaChoK/sowrvFXVp4rm4yJhfOZiIn2'
    '+EzERBjXinmHwdi5mV5/ZTQU/JXRUMzxmYiJ9vQDPOfV5nx4zhfEuMZfGca1ujNXGNdaeIfwmTLgMxET4TOpYFzjr6zx3CwP'
    'XRl/ZTQU/JXRUPT6UgdjOR/6QY7vrcNnwl8ZxrUJFgkaij3GNf7KaChoKGgoMK7t8pnwV7b3vAC3zx7jGg2lgOcFGNfwXNFQ'
    'iuUzERPt+SvDuIbPpO7MFcY1/spoKGgoMK7z/R4LfKZsc2X8lQvwW8dfGT6TAW6fg+dq/8wVDQUNBQ0Fz3kj/spfe29dCtVQ'
    '8FeGz4S/MhpKCWeuaCg2vseChmLqeQHPeXt8JvyV4TN93LcVf+Vsc2U0FDQUNBR4rhq4fc46z/VNubLJmIi/MjHRGIuEmKjg'
    'HQwtXmFoKOoZ12go9ryF0VDgM6nzCoPPZMMbCD6TPWZdptw+NBQ0FM4b8Ve2ynOF21eAhlJqTITPREy07i0saChoKGgo+Cuj'
    'oZTMc8Vz3h6fCc/5AjSUAj3nYVzDuIbnir8yGgr+ylq+5wq3Dz7TV/N4+ExZ5cpw+9BQzGoo8FzRUPBXRkMxyGciJhpl1uE5'
    'n7d+gL8yjGv8ldFQ9J6boaGUfOYKnylvv3VBQ9GeK+M5D+Na3Zlrqf7KWvzWhTPX7PyV0VDQUIiJ8JmIifgrl6Kh4K+MhpK7'
    'V5hw5sp5IxpKqfqBeQ2lQD4T/srwmRSfm8G4fvd76wVy+9BQ0FDguRITrfKZ8Jw36q9MTMRfGcb1977nKpy5wrhWc26GhoKG'
    'AuNauzcQjGtTuTL+yvYY13D70FDQUDhvREOxy2fCc94en4mYCJ8JxjX+ymgoaChoKGgoaCgKvYHwnC+ez4TnvD0+E9w+GNcf'
    'Z1yjoeh5bx0NBQ0Ff+Xscj64ffCZ1J25wmfK2zdC0FDQUNBQYFwb5TOV6q8Mnwl/ZRjXn9VQ8JyHcY2GAuMaDQUNBX9l+Ez4'
    'K5vmM2UfD+AzERNhXKOhwLgu48wVf2U0FPyVy/ach89ETITPBLcPDQUNRYuGgr8y542ZzsF/mHhMDw=='
)
# 31.12.2026 HB satış bilgisi Excel'inden yalnız onaylı ilanların komisyonu.
# (merkez SKU: (barkod, yüzde)); canlı oran değildir, değiştirilebilir.
HB_COMMISSION_SNAPSHOT={'KD-0723': ('3014260107246', '17'),
 'KD-0724': ('3014260107277', '17'),
 'KD-0726': ('3014260243531', '17'),
 'KD-0728': ('3014260331306', '17'),
 'KD-0729': ('3014260782849', '17'),
 'KD-0733': ('3574661450933', '17'),
 'KD-0746': ('3600523193332', '17'),
 'KD-0748': ('3600523193363', '17'),
 'KD-0749': ('3600523388158', '17'),
 'KD-0750': ('3600523834365', '15'),
 'KD-0760': ('4005900008862', '17'),
 'KD-0794': ('4015400336709', '17'),
 'KD-0804': ('4210201220718', '17'),
 'KD-0805': ('4210201314639', '14.5'),
 'KD-0817': ('4210201387374', '14.5'),
 'KD-0821': ('4210201427087', '14.5'),
 'KD-0822': ('4210201434962', '14.5'),
 'KD-0833': ('5000394150393', '13.56'),
 'KD-0838': ('7702018020676', '17'),
 'KD-0839': ('7702018037155', '17'),
 'KD-0841': ('7702018084906', '17'),
 'KD-0842': ('7702018085514', '17'),
 'KD-0844': ('7702018085927', '17'),
 'KD-0845': ('7702018273386', '17'),
 'KD-0846': ('7702018301744', '17'),
 'KD-0847': ('7702018334919', '17'),
 'KD-0848': ('7702018390816', '17'),
 'KD-0849': ('7702018412488', '17'),
 'KD-0850': ('7702018457281', '17'),
 'KD-0852': ('7702018462513', '17'),
 'KD-0853': ('7702018462544', '17'),
 'KD-0854': ('7702018469765', '17'),
 'KD-0858': ('7702018518128', '17'),
 'KD-0860': ('7702018578221', '17'),
 'KD-0863': ('7702018578283', '17'),
 'KD-0867': ('7702018866984', '17'),
 'KD-0868': ('7702018867011', '17'),
 'KD-0869': ('7702018867059', '17'),
 'KD-0870': ('7702018886364', '17'),
 'KD-0877': ('8006530030465', '17'),
 'KD-0878': ('8006530101271', '17'),
 'KD-0882': ('8006540478158', '13'),
 'KD-0883': ('8006540646243', '15'),
 'KD-0891': ('8006540845721', '17'),
 'KD-0892': ('8006540845851', '17'),
 'KD-0893': ('8006540845950', '17'),
 'KD-0894': ('8006540846018', '17'),
 'KD-0895': ('8006540846063', '17'),
 'KD-0899': ('8421225306555', '19.49'),
 'KD-0900': ('8421225306579', '19.49'),
 'KD-0906': ('8681291001451', '17'),
 'KD-0907': ('8681291001727', '17'),
 'KD-0916': ('8681291341410', '17'),
 'KD-0927': ('8683130022559', '17'),
 'KD-0955': ('8684350167082', '17'),
 'KD-0970': ('8690637811470', '17'),
 'KD-0971': ('8690637811593', '17'),
 'KD-0988': ('8697404774723', '13'),
 'KD-0992': ('8697916018964', '17'),
 'KD-1004': ('8700216066556', '17'),
 'KD-1020': ('8700216348973', '14.5'),
 'KD-1022': ('8700216356794', '17'),
 'KD-1023': ('8700216357227', '17'),
 'KD-1026': ('8700216392389', '17'),
 'KD-1046': ('8700216639484', '17'),
 'KD-1052': ('8700216820400', '12'),
 'KD-1053': ('8700216873284', '17'),
 'KD-1054': ('8700216873727', '17'),
 'KD-1055': ('8700216878333', '17'),
 'KD-1060': ('8700216946377', '17'),
 'KD-1061': ('8700216946414', '17'),
 'KD-1062': ('8700216946438', '17'),
 'KD-1065': ('8700216986502', '17'),
 'KD-1070': ('8720181153617', '17')}


@st.cache_data(show_spinner=False)
def hb_tariff_table():
    import zlib
    raw=zlib.decompress(base64.b64decode(HB_TARIFF_PACKED)).decode("ascii")
    table=[]
    prev=[0]*11
    for line in raw.splitlines():
        deltas=tuple(int(x) for x in line.split(","))
        if len(deltas)!=11:
            raise ValueError("Hepsiburada kargo tarifesi okunamadı.")
        prev=[a+b for a,b in zip(prev,deltas)]
        if any(v<0 for v in prev):
            raise ValueError("Hepsiburada kargo tarifesi okunamadı.")
        table.append(tuple(prev))
    if len(table)!=4501:
        raise ValueError("Hepsiburada kargo tarifesi okunamadı.")
    return tuple(table)


def hb_gross_fee(net):
    return (net*(1+HB_FEE_VAT/100)).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)


def hb_fee_bands(carrier,desi,eligible,normal_service=None):
    if carrier not in HB_CARRIERS or type(desi) is not int or not 0<=desi<=4500:
        raise ValueError("Kargo firması veya faturaya esas tam desiyi kontrol et.")
    cents=hb_tariff_table()[desi][HB_CARRIERS.index(carrier)]
    if cents<=0:
        raise ValueError("Bu kargo firması/desi için PDF'de fiyat yok. Başka firma veya manuel hesap seç.")
    normal=hb_gross_fee(Decimal(cents)/100)
    service=hb_gross_fee(HB_SERVICE_EXVAT) if normal_service is None else normal_service
    if service<0:
        raise ValueError("Hizmet bedeli negatif olamaz.")
    if eligible and carrier in HB_BAREM_CARRIERS:
        return [(Decimal(0),Decimal(200),hb_gross_fee(HB_BAREM_LOW),Decimal(0),"Alt barem"),
                (Decimal(200),Decimal(400),hb_gross_fee(HB_BAREM_HIGH),Decimal(0),"Üst barem"),
                (Decimal(400),None,normal,service,"Desi tarifesi")]
    return [(Decimal(0),None,normal,service,"Desi tarifesi")]


def hb_order_amounts(price,qty,vat,discount=Decimal(0)):
    # Hepsiburada'nın kendisinin karşıladığı indirim: müşteri az öder,
    # satıcı liste fiyatı kadar gelir elde eder (örnek HB hakediş ekranına göre).
    gross=(price*qty).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)
    if discount<0 or discount>=gross:
        raise ValueError("HB'nin karşıladığı indirim, toplam liste fiyatından düşük olmalı.")
    buyer=gross-discount
    buyer_net=buyer-profit_vat_part(buyer,vat)
    return gross,buyer,buyer_net


def hb_collection_fee(price,qty,vat,discount=Decimal(0)):
    # Tahsilat, müşterinin ödediği KDV hariç tutarın %0,8'i + %20 KDV.
    _,_,buyer_net=hb_order_amounts(price,qty,vat,discount)
    base=(buyer_net*HB_COLLECTION_RATE).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)
    return hb_gross_fee(base)


def hb_profit_band(bands,price,qty,discount=Decimal(0)):
    # Barem için müşterinin KDV dahil sipariş tutarı esas alınır.
    gross=(price*qty).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)-discount
    if gross<=0:
        raise ValueError("Müşterinin ödediği tutar pozitif olmalı.")
    return next(b for b in bands if b[0]<=gross and (b[1] is None or gross<b[1]))


def hb_profit_expenses(expenses,band,collection):
    return [("Kargo",band[2],HB_FEE_VAT),("Hizmet bedeli",band[3],HB_FEE_VAT),
            ("Tahsilat yönetim bedeli (%0,8 + KDV)",collection,HB_FEE_VAT),*expenses]


def hb_profit_result(cost,price,common,bands):
    qty,rate,amount,product_vat,commission_vat,expenses,withholding,discount=common
    gross,buyer,buyer_net=hb_order_amounts(price,qty,product_vat,discount)
    band=hb_profit_band(bands,price,qty,discount)
    fee=hb_collection_fee(price,qty,product_vat,discount)
    # Komisyon indirim öncesi liste fiyatından hesaplanır.
    # Muhasebe kârı için destek dahil gelir ürünün KDV oranında varsayılır.
    # Stopaj ise gönderilen gerçek örnek gibi müşterinin net ödeme tutarından ayrılır.
    result=simple_profit_result(cost,price,qty,rate,amount,product_vat,commission_vat,
                                hb_profit_expenses(expenses,band,fee),False)
    stopaj=(buyer_net*Decimal("0.01")).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP) if withholding else Decimal(0)
    commission=result["lines"][1][1]
    # Kullanıcının talebiyle fiyatlandırmada tam vergi karşılığına ek olarak
    # hakediş stopajı da ihtiyat payı olarak ayrılır. Muhasebe kârı değildir.
    # Kullanıcının fiyatlandırma varsayımı: brüt masraf sonrası kazancı
    # sabit %20 KDV ile sadeleştir; gerçek ürün/gider KDV hesabını karıştırma.
    cent=Decimal("0.01")
    pricing_gross=result["gross"]-result["costs"]
    pricing_base=(pricing_gross/Decimal("1.20")).quantize(cent,rounding=ROUND_HALF_UP)
    pricing_tax=(max(Decimal(0),pricing_base)*Decimal("0.25")).quantize(cent,rounding=ROUND_HALF_UP)
    pricing_after_tax=pricing_base-pricing_tax
    pricing_net=pricing_after_tax-stopaj
    result.update({"stopaj":stopaj,"conservative":pricing_net,
                   "pricing_after_tax":pricing_after_tax,
                   "pricing_gross":pricing_gross,"pricing_base":pricing_base,"pricing_tax":pricing_tax,
                   "hb_tax_remaining":max(Decimal(0),pricing_tax-stopaj),
                   "hb_tax_credit":max(Decimal(0),stopaj-pricing_tax),
                   "hb_discount":discount,"hb_customer_gross":buyer,"hb_customer_net":buyer_net,
                   "hb_hakediş":gross-commission-band[2]-band[3]-fee-stopaj})
    result["margin"]=result["conservative"]/result["net_sales"]*100 if result["net_sales"]>0 else Decimal(0)
    return result,band,fee


def hb_profit_target(cost,common,bands,goal_unit=None,goal_margin=None):
    # Her barem için kargo ve hizmet ayrı. Tahsilat bedeli yeni fiyata göre yeniden hesaplanır.
    qty,rate,amount,product_vat,commission_vat,expenses,withholding,discount=common
    cent=Decimal("0.01")
    max_price=Decimal("9999999999.99")
    sales_factor=Decimal(100)/(100+product_vat)
    variable_commission=rate/100 if rate is not None else Decimal(0)
    # Hedef, ana ekrandaki sabit %20 KDV ve %25 vergi varsayımına göre.
    pricing_factor=Decimal("0.75")/Decimal("1.20")
    gross_collection_factor=sales_factor*HB_COLLECTION_RATE*(1+HB_FEE_VAT/100)
    stopaj_factor=sales_factor*Decimal("0.01") if withholding else Decimal(0)
    effective_slope=pricing_factor*(1-variable_commission-gross_collection_factor)-stopaj_factor
    # Fiyatlandırma hedefi de en son ayrı stopaj kesintisini içerir.
    if goal_margin is not None:
        effective_slope-=sales_factor*goal_margin/100
    if effective_slope<=0:
        return None
    purchase=(cost*qty).quantize(cent,rounding=ROUND_HALF_UP)
    goal=goal_unit*qty if goal_unit is not None else Decimal(0)
    options=[]
    for band in bands:
        fixed=purchase
        if amount is not None:
            fixed+=amount
        fixed+=band[2]+band[3]+sum((v for _,v,_ in expenses),Decimal(0))
        floor=ty_minimum_band_price(discount+max(cent,band[0]),qty,product_vat,False)
        ceiling=min(max_price,ty_minimum_band_price(discount+band[1],qty,product_vat,False)-cent) if band[1] is not None else max_price
        if floor>ceiling:
            continue
        # Sabit, HB tarafından ödenen indirim komisyon/gross geliri düşürmez.
        # Müşterinin ödediği tutar üzerinden hesaplanan tahsilat bedelini azaltır.
        discount_benefit=(gross_collection_factor*pricing_factor+stopaj_factor)*discount
        denom=qty*effective_slope
        ideal=(fixed*pricing_factor+goal-discount_benefit)/denom
        # Kuruş yuvarlama sapmaları için düşük tahminden başlayıp gerçek formülü denetle.
        # Uç düşük eğimde güvenli üst tahmini kullan (daha yüksek öneri olabilir).
        buffer=Decimal("0.20")/denom
        if buffer/cent<=Decimal(25000):
            start=max(floor,cent,(ideal-buffer).quantize(cent,rounding=ROUND_CEILING))
        else:
            start=max(floor,cent,(ideal+buffer).quantize(cent,rounding=ROUND_CEILING))
        if start>ceiling:
            # Dar bir baremde üst sınırı mutlaka test et.
            start=ceiling
        price=start
        for _ in range(50005):
            if price>ceiling:
                break
            result,actual,_=hb_profit_result(cost,price,common,bands)
            if actual==band and result["conservative"]>=goal and (goal_margin is None or result["margin"]>=goal_margin):
                options.append(price);break
            price+=cent
    return min(options) if options else None


def hb_profit_caption(band,fee):
    st.caption(f"{band[4]} · Kargo: {purchase_money(band[2])} · Hizmet: {purchase_money(band[3])} · Tahsilat: {purchase_money(fee)} (KDV dahil)")


def hb_profit_details(result,product_vat,withholding):
    def show_rows(rows):
        table=["| İşlem | Tutar |","| :--- | ---: |"]
        for label,value,total in rows:
            label=f"**{label}**" if total else label
            amount=purchase_money(value)
            if total:
                amount=f"**{amount}**"
            table.append(f"| {label} | {amount} |")
        st.markdown("\n".join(table))

    with st.expander("Satış ve masraflar (KDV dahil)",expanded=False):
        rows=[("Müşterinin ödediği tutar (KDV dahil)",result["hb_customer_gross"],False)]
        if result["hb_discount"]>0:
            rows.extend([
                ("HB'nin karşıladığı indirim desteği",result["hb_discount"],False),
                ("Satıcının toplam satış geliri",result["gross"],True),
            ])
        rows.extend((label,-value,False) for label,value,vat in result["lines"])
        rows.extend([
            ("Toplam masraf (KDV dahil)",-result["costs"],False),
            ("Masraflar sonrası kazanç (KDV dahil)",result["gross"]-result["costs"],True),
        ])
        show_rows(rows)

    with st.expander("Fiyatlandırma hesabı ve ayrı KDV bilgisi",expanded=False):
        show_rows([
            ("Masraflar sonrası kazanç (KDV dahil)",result["pricing_gross"],False),
            ("KDV hariç varsayımsal kazanç (÷ 1,20)",result["pricing_base"],False),
            ("Tahmini gelir vergisi karşılığı (%25)",-result["pricing_tax"],False),
            ("Gelir vergisinden sonra kalan",result["pricing_after_tax"],False),
            ("HB stopajı (%1)" if withholding else "HB stopajı (kapalı)",-result["stopaj"],False),
            ("Fiyatlandırma için tahmini net kazanç",result["conservative"],True),
        ])
        st.caption("Tüm ürünlerde sabit %20 KDV ayırma varsayımı kullanılır. Bu yaklaşık fiyatlandırma hesabıdır; gerçek vergi matrahı değildir.")
        if result["vat_difference"]<0:
            st.write("Tahmini indirilecek KDV fazlası (kazanca dahil değil):",purchase_money(-result["vat_difference"]))
        else:
            st.write("Tahmini ödenecek KDV (ayrı bilgi):",purchase_money(result["vat_difference"]))
        st.caption(f"Ürün kartındaki KDV: %{product_vat:g}. Satış ve belgeli giderlerin KDV oranlarından hesaplanan dönem dışı tahmindir; nakit iade veya kesin ödeme tutarı değildir.")

    with st.expander("Hepsiburada hakediş bilgisi",expanded=False):
        show_rows([
            ("HB'nin kestiği stopaj (%1)" if withholding else "HB stopajı (kapalı)",result["stopaj"],False),
            ("Tahmini HB hakedişi (stopaj düşülmüş)",result["hb_hakediş"],True),
        ])
        st.caption("Hakediş hesabında stopaj bir kez kesilir. Fiyatlandırmada ise tam varsayımsal vergi karşılığına ek olarak stopaj ayrı ihtiyat payı olarak düşülür; bu kesin muhasebe kârı değildir.")


def hb_profit_page(item,cost,product_vat):
    sku=text(item.get("sku"))
    key="hb_profit_"+sku
    st.markdown("#### Masraflar")
    st.caption("Liste fiyatı ile Hepsiburada'nın müşteriye sağladığı indirim ayrı hesaplanır. Tek paket. Hiçbir fiyat veya stok kaydedilmez.")
    commission=HB_COMMISSION_SNAPSHOT.get(sku)
    snapshot_rate=commission[1] if commission and text(item.get("barcode"))==commission[0] else ""
    a,b=st.columns(2)
    mode=a.radio("Komisyon biçimi",["Yüzde (%)","Tutar (TL)"],horizontal=True,key=key+"_mode")
    comm_text=b.text_input("Komisyon (%)" if mode=="Yüzde (%)" else "Komisyon tutarı (TL)",
                           value=snapshot_rate if mode=="Yüzde (%)" else "",placeholder="Güncel oranı gir",key=key+"_comm_"+mode)
    if snapshot_rate and mode=="Yüzde (%)":
        st.caption(f"31.12.2026 Hepsiburada Excel'indeki komisyon: %{snapshot_rate} + KDV varsayımıyla. Canlı oran değildir; güncel panel oranıyla değiştirebilirsin.")
    discount_text=st.text_input("Hepsiburada'nın karşıladığı indirim (sipariş toplamı, TL)",value="0",key=key+"_hb_discount",
                                help="Yalnız HB'nin satıcıya ödediği destek tutarı. Satıcı tarafından karşılanan indirimi buraya yazma; liste fiyatını net satıcı satış fiyatına göre gir.")
    tariff_mode=st.radio("Kargo ve hizmet bedeli",["Hepsiburada otomatik tarife","Manuel"],horizontal=True,key=key+"_tariff")
    bands=None
    qty=1
    carrier=None
    eligible=False
    desi=1
    try:
        if tariff_mode=="Hepsiburada otomatik tarife":
            a,b=st.columns(2)
            carrier=a.selectbox("Kargo firması",HB_CARRIERS,index=2,key=key+"_carrier")
            desi=b.number_input("Paket desisi (faturaya esas)",min_value=0,max_value=4500,value=1,step=1,key=key+"_desi")
            eligible=False
            if carrier in HB_BAREM_CARRIERS:
                eligible=st.checkbox("Barem şartlarını sağlıyorum (0–1 gün termin ve barem destekli gönderi)",value=False,key=key+"_barem")
            else:
                st.caption("Bu kargo firmasında barem desteği yok; desi tarifesi uygulanır.")
            with st.expander("Hizmet bedeli özel durum ayarı",expanded=False):
                service_override=st.checkbox("Barem dışındaki hizmet bedelim farklı",value=False,key=key+"_override_service")
                override_text=st.text_input("Barem dışı hizmet bedeli (KDV dahil TL)",value="0",key=key+"_override_service_value") if service_override else ""
            service_value=profit_decimal(override_text,"Hizmet bedeli") if service_override else None
            bands=hb_fee_bands(carrier,int(desi),eligible,service_value)
            if eligible:
                st.caption("KDV dahil müşteri siparişi: 0–199,99 TL → 52,79 TL kargo; 200–399,99 TL → 91,19 TL kargo. Her iki baremde hizmet bedeli 0 TL. 400 TL'den itibaren desi + "+purchase_money(bands[-1][3])+" hizmet.")
            else:
                st.caption(f"Desi kargosu: {purchase_money(bands[-1][2])} · Hizmet: {purchase_money(bands[-1][3])} (KDV dahil).")
            st.caption("Kaynak: 01.12.2026 HB kargo PDF'i ve barem duyurusu. İleri tarihli tarife, mağaza özel anlaşmaları veya ek taşıma ücretleri farklıysa manuel seç.")
        else:
            a,b=st.columns(2)
            sh=a.text_input("Kargo (KDV dahil TL)",placeholder="Kargo tutarı",key=key+"_manual_shipping")
            svc=b.text_input("Hizmet bedeli (KDV dahil TL)",value="13,19",key=key+"_manual_service")
            if text(sh) and text(svc):
                bands=[(Decimal(0),None,profit_decimal(sh,"Kargo"),profit_decimal(svc,"Hizmet bedeli"),"Manuel tarife")]
    except ValueError as exc:
        st.warning(str(exc));bands=None
    a,b=st.columns(2)
    invoice_text=a.text_input("Fatura kesim bedeli (TL)",value="0",key=key+"_invoice")
    packing_text=b.text_input("Paketleme (TL)",value="0",key=key+"_packing")
    st.caption("Tahsilat yönetim bedeli: KDV hariç siparişin %0,8'i + %20 KDV (otomatik).")
    with st.expander("Diğer ayarlar",expanded=False):
        qty=st.number_input("Sipariş adedi",min_value=1,max_value=100000,value=1,step=1,key=key+"_qty")
        other_text=st.text_input("Diğer giderler (KDV dahil TL)",value="0",key=key+"_other")
        stopaj=st.checkbox("HB %1 stopaj kesintisini dahil et",value=True,key=key+"_stopaj")
        st.caption("Stopaj, fiyatlandırmada gelir vergisinden sonra ayrıca düşülür.")
        commission_excluded=st.checkbox("Girilen komisyon yüzdesi KDV hariç",value=True,key=key+"_comm_excl") if mode=="Yüzde (%)" else False
        commission_vat_text=st.text_input("Komisyon KDV (%)",value="20",key=key+"_comm_vat")
        a,b,c=st.columns(3)
        inv_vat=a.text_input("Fatura KDV (%)",value="20",key=key+"_inv_vat")
        pack_vat=b.text_input("Paketleme KDV (%)",value="20",key=key+"_pack_vat")
        other_vat=c.text_input("Diğer gider KDV (%)",value="20",key=key+"_other_vat")
        st.caption("Komisyon, liste fiyatından hesaplanır; paneldeki oran varsayılan olarak KDV hariçtir (örneğin %14,5 → KDV dahil %17,4). KDV dahil oran giriyorsan kutuyu kaldır. Tahsilat, stopaj ve barem müşterinin ödediği tutardan hesaplanır. Birden fazla paket, iade veya özel kesinti varsa manuel hesapla.")
    common=None
    if not text(comm_text):
        st.info("Komisyon oranını veya tutarını gir. Komisyon yoksa 0 yaz.")
    elif bands is None:
        st.info("Kargo ve hizmet bedeli bilgilerini tamamla.")
    else:
        try:
            commission_vat=profit_decimal(commission_vat_text,"Komisyon KDV","100")
            rate=None
            amount=None
            if mode=="Yüzde (%)":
                rate=profit_decimal(comm_text,"Komisyon","100",places=4)
                if commission_excluded:
                    rate*=1+commission_vat/100
                if rate>=100:
                    raise ValueError("KDV dahil komisyon oranı %100'den düşük olmalı.")
            else:
                amount=profit_decimal(comm_text,"Komisyon tutarı")
            expenses=[("Fatura kesim bedeli",profit_decimal(invoice_text,"Fatura"),profit_decimal(inv_vat,"Fatura KDV","100")),
                      ("Paketleme",profit_decimal(packing_text,"Paketleme"),profit_decimal(pack_vat,"Paketleme KDV","100")),
                      ("Diğer giderler",profit_decimal(other_text,"Diğer gider"),profit_decimal(other_vat,"Diğer KDV","100"))]
            discount=profit_decimal(discount_text,"Hepsiburada indirimi")
            common=(int(qty),rate,amount,product_vat,commission_vat,expenses,stopaj,discount)
        except ValueError as exc:
            st.error(str(exc))
    st.divider()
    left,right=st.columns(2)
    with left:
        st.markdown("#### Satıştan ne kalır?")
        price_text=st.text_input("Liste fiyatı (KDV dahil birim TL)",value=format_number(item.get("hepsiburada"),2),key=key+"_price")
        if common is not None and text(price_text):
            try:
                price=profit_decimal(price_text,"Satış fiyatı","9999999999.99")
                if price<=0:
                    raise ValueError("Pozitif satış fiyatı gir.")
                result,band,fee=hb_profit_result(cost,price,common,bands)
                hb_profit_caption(band,fee)
                remaining=result["pricing_gross"]
                st.metric("Masraflar sonrası kazanç (KDV dahil)",purchase_money(remaining))
                st.write("KDV hariç varsayımsal kazanç (÷ 1,20):",purchase_money(result["pricing_base"]))
                st.write("Tahmini gelir vergisi karşılığı (%25):",purchase_money(result["pricing_tax"]))
                st.write("Gelir vergisinden sonra kalan:",purchase_money(result["pricing_after_tax"]))
                st.write("HB stopajı (%1)" if stopaj else "HB stopajı (kapalı)",purchase_money(-result["stopaj"]))
                st.metric("Fiyatlandırma için tahmini net kazanç",purchase_money(result["conservative"]))
                if result["vat_difference"]<0:
                    st.caption("Tahmini indirilecek KDV fazlası (kazanca eklenmez): "+purchase_money(-result["vat_difference"]))
                else:
                    st.caption("Tahmini ödenecek KDV (ayrı bilgi): "+purchase_money(result["vat_difference"]))
                st.caption("Sabit %20 KDV ve %25 gelir vergisi varsayımı; gerçek muhasebe kârı değildir.")
                if qty>1:
                    st.write("Ürün başına KDV dahil kazanç:",purchase_money(remaining/qty))
                if result["conservative"]<0:
                    st.error("Bu fiyatlandırma hesabında tahmini zarar var.")
                hb_profit_details(result,product_vat,stopaj)
            except ValueError as exc:
                st.error(str(exc))
    with right:
        st.markdown("#### Vergi sonrası hedef kâr için kaça satmalıyım?")
        target_mode=st.radio("Hedef türü",["Net TL / ürün","Kâr oranı (%)"],horizontal=True,key=key+"_target_mode")
        target_text=st.text_input("Ürün başına hedef net kâr (TL)" if target_mode=="Net TL / ürün" else "Hedef kâr oranı (%)",value="15" if target_mode=="Net TL / ürün" else "20",key=key+"_target_"+target_mode)
        if common is not None and text(target_text):
            try:
                is_amount=target_mode=="Net TL / ürün"
                goal=profit_decimal(target_text,"Hedef kâr","999999999.99" if is_amount else "99.99")
                suggested=hb_profit_target(cost,common,bands,goal_unit=goal if is_amount else None,goal_margin=None if is_amount else goal)
                if suggested is None:
                    st.warning("Seçilen giderlerle geçerli hedef fiyat bulunamadı.")
                else:
                    result,band,fee=hb_profit_result(cost,suggested,common,bands)
                    hb_profit_caption(band,fee)
                    st.caption(f"Müşteri ödemesi: {purchase_money(result['hb_customer_gross'])} · Tahmini HB hakedişi: {purchase_money(result['hb_hakediş'])}")
                    st.metric("Önerilen birim liste fiyatı (KDV dahil)",purchase_money(suggested))
                    st.caption(f"Ürün başına fiyatlandırma net kazancı: {purchase_money(result['conservative']/qty)} · KDV hariç satışa göre kâr oranı: %{result['margin']:.2f}")
                    if qty>1:
                        st.write("Toplam sipariş kârı:",purchase_money(result["conservative"]))
                    hb_profit_details(result,product_vat,stopaj)
            except ValueError as exc:
                st.error(str(exc))
    st.caption("Fiyatlandırma tahmini: KDV dahil masraf sonrası kazanç ÷ 1,20; pozitif kalan üzerinden %25 vergi karşılığı; en son müşterinin KDV hariç ödemesinden %1 stopaj. KDV bilgisi kazanca katılmaz. Stopaj, bu ihtiyatlı hesapta ayrıca ayrılır; kesin muhasebe kârı değildir. Alış, satış veya stok kayıtları değişmez.")


def profit_page(rows):
    st.subheader("Kâr Hesaplama")
    query=st.text_input("Ürün adı, barkod veya SKU ara",key="simple_profit_search")
    item=pick_product(find_products(rows,query),"simple_profit_product")
    if not item:
        return
    sku=item["sku"]
    st.write(item["name"])
    if item.get("cost") is None or item.get("vat") is None:
        st.warning("Ürünün alış maliyeti veya KDV oranı tanımlı değil.")
        return
    try:
        cost=profit_decimal(item["cost"],"Alış maliyeti","999999999.999",places=3)
        product_vat=profit_decimal(item["vat"],"Ürün KDV oranı","100")
    except ValueError as exc:
        st.error(str(exc))
        return
    a,b=st.columns(2)
    a.metric("Birim alış fiyatı (KDV dahil)",purchase_money(cost,3))
    b.caption(f"Ürün KDV: %{product_vat:g} · Merkez stok: {int(item.get('stock') or 0)}")
    if cost==0:
        if not st.checkbox("0 TL alış maliyetinin doğru olduğunu onaylıyorum.",key="simple_profit_zero_"+sku):
            return
    channel=st.selectbox("Pazaryeri / mağaza",list(CHANNELS),format_func=lambda k:CHANNELS[k],key="simple_profit_channel")
    if channel=="hepsiburada":
        hb_profit_page(item,cost,product_vat)
        return
    key="simple_profit_"+sku+"_"+channel
    st.markdown("#### Masraflar")
    st.caption("KDV dahil tutarlar. Giderleri siparişin tamamı için gir.")
    a,b=st.columns(2)
    commission_mode=a.radio("Komisyon biçimi",["Yüzde (%)","Tutar (TL)"],horizontal=True,key=key+"_comm_mode")
    commission_text=b.text_input("Komisyon (%)" if commission_mode=="Yüzde (%)" else "Komisyon tutarı (TL)",
                                placeholder="Örnek: 19",key=key+"_comm_"+commission_mode)
    auto_tariff = False
    bands = None
    platform = None
    net_basis = True
    if channel in ("trendyol", "trendyol_esare"):
        tariff_mode = st.radio("Kargo ve platform ücreti", ["Manuel", "Trendyol 2027 tarifesi"],
                               index=1, horizontal=True, key=key+"_ty_mode")
        auto_tariff = tariff_mode == "Trendyol 2027 tarifesi"
    if auto_tariff:
        st.caption("Tek paket için 4 Ocak 2027 kargo ve 1 Şubat 2027 platform tarifesi. Gelecek tarihli fiyat planlaması yapabilirsin.")
        a,b=st.columns(2)
        carrier=a.selectbox("Kargo firması",TY_CARRIERS,index=None,placeholder="Firma seç",key=key+"_ty_carrier")
        desi=b.number_input("Paket desisi (faturaya esas)",min_value=0,max_value=500,value=1,step=1,key=key+"_ty_desi")
        dispatch=st.selectbox("Kargoya teslim koşulu",[
            "Standart / geç teslim veya 1 günden fazla termin",
            "0 veya 1 gün termin, zamanında teslim (Bugün Kargoda değil)",
            "Bugün Kargoda etiketli ve aynı gün taşıma"
        ],key=key+"_ty_dispatch")
        on_time = dispatch != "Standart / geç teslim veya 1 günden fazla termin"
        same_day = dispatch == "Bugün Kargoda etiketli ve aynı gün taşıma"
        with st.expander("Tarife tarihi ve barem ayarları", expanded=False):
            today_tr = (datetime.now(timezone.utc)+timedelta(hours=3)).date()
            planning_date = max(today_tr, TY_BAND_CHANGE)
            a,b=st.columns(2)
            order_date=a.date_input("Sipariş tarihi",value=planning_date,key=key+"_ty_order_date")
            ship_date=b.date_input("Taşıma statüsüne geçiş tarihi",value=planning_date,key=key+"_ty_ship_date")
            barem_enabled=st.checkbox("Barem desteği uygulanıyor",value=True,key=key+"_ty_barem")
            basis=st.radio("Baremde esas alınan paket tutarı",["KDV hariç", "KDV dahil"],horizontal=True,key=key+"_ty_basis",
                           help="Duyurudaki barem tablosunda paket tutarı KDV hariç olarak işaretlenmiştir. Satıcı panelindeki uygulamayla farklıysa değiştir.")
            net_basis=basis=="KDV hariç"
            st.caption("Barem eşikleri sipariş tarihine; kargo ve platform tarifesi taşıma tarihine bağlı. Sepet indirimi veya paket bölme varsa manuel hesapla.")
        st.caption(f"Sipariş: {order_date:%d.%m.%Y} · Taşıma: {ship_date:%d.%m.%Y} · Barem: {basis} paket tutarı")
        if ship_date < TY_SERVICE_CHANGE:
            manual_platform_text=st.text_input("Platform hizmet bedeli (KDV dahil TL)",placeholder="Eski tarifeden gir",key=key+"_ty_old_platform")
        else:
            manual_platform_text=""
        try:
            if carrier is not None:
                bands=ty_shipping_bands(carrier,int(desi),order_date,ship_date,on_time,barem_enabled)
                manual_fee=profit_decimal(manual_platform_text,"Platform hizmet bedeli") if text(manual_platform_text) else None
                platform=ty_service_fee(ship_date,same_day,manual_fee)
                if int(desi)>30 and carrier not in ("CEVA","Horoz"):
                    st.warning("30 desi üzeri taşıma için kargo şubesiyle mutabakat gerekli.")
                st.caption("Kargo (KDV dahil): "+" · ".join(f"{b[3]} {purchase_money(b[2])}" for b in bands)+f" · Platform: {purchase_money(platform)}")
            else:
                st.info("Otomatik kargo hesabı için firma seç.")
        except ValueError as exc:
            bands=None
            st.warning(str(exc))
        shipping_text=platform_text=""
    else:
        a,b=st.columns(2)
        shipping_text=a.text_input("Kargo (TL)",placeholder="0",key=key+"_shipping")
        platform_text=b.text_input("Platform hizmet bedeli (TL)",value="0",key=key+"_platform")
    a,b=st.columns(2)
    invoice_text=a.text_input("Fatura kesim bedeli (TL)",value="0",key=key+"_invoice")
    packing_text=b.text_input("Paketleme (TL)",value="0",key=key+"_packing")
    with st.expander("Diğer ayarlar",expanded=False):
        qty=st.number_input("Sipariş adedi",min_value=1,max_value=100000,value=1,step=1,key=key+"_qty")
        other_text=st.text_input("Diğer giderler (KDV dahil TL)",value="0",key=key+"_other")
        stopaj_enabled=st.checkbox("%1 stopaj ayrıca ayrılsın",value=True,key=key+"_stopaj")
        st.caption("Tüm gider KDV oranları başlangıçta %20 varsayılır. Fatura oranına göre güncelle; indirilecek KDV yoksa 0 yaz.")
        if commission_mode=="Yüzde (%)":
            commission_excluded=st.checkbox("Girilen komisyon yüzdesi KDV hariç",value=False,key=key+"_comm_excl")
            charged_vat_text=st.text_input("Komisyona eklenen KDV (%)",value="20",key=key+"_charged_vat") if commission_excluded else "0"
        else:
            charged_vat_text="0"
        commission_vat_text=st.text_input("Komisyon indirilecek KDV (%)",value="20",key=key+"_comm_vat")
        a,b,c=st.columns(3)
        if auto_tariff:
            shipping_vat_text="20"
            platform_vat_text="20"
            a.caption("Kargo KDV: %20")
            b.caption("Platform KDV: %20")
        else:
            shipping_vat_text=a.text_input("Kargo KDV (%)",value="20",key=key+"_shipping_vat")
            platform_vat_text=b.text_input("Platform KDV (%)",value="20",key=key+"_platform_vat")
        invoice_vat_text=c.text_input("Fatura KDV (%)",value="20",key=key+"_invoice_vat")
        a,b=st.columns(2)
        packing_vat_text=a.text_input("Paketleme KDV (%)",value="20",key=key+"_packing_vat")
        other_vat_text=b.text_input("Diğer gider KDV (%)",value="20",key=key+"_other_vat")
    common=None
    if not text(commission_text):
        st.info("Komisyon oranını veya tutarını gir. Komisyon yoksa 0 yaz.")
    elif auto_tariff and (bands is None or platform is None):
        st.info("Otomatik tarife bilgilerini tamamla.")
    elif not auto_tariff and not text(shipping_text):
        st.info("Kargo tutarını gir. Gider yoksa 0 yaz.")
    else:
        try:
            rate=None
            amount=None
            if commission_mode=="Yüzde (%)":
                rate=profit_decimal(commission_text,"Komisyon","100",places=4)
                rate*=1+profit_decimal(charged_vat_text,"Komisyona eklenen KDV","100")/100
                if rate>=100:
                    raise ValueError("KDV dahil komisyon oranı %100'den düşük olmalı.")
            else:
                amount=profit_decimal(commission_text,"Komisyon tutarı")
            commission_vat=profit_decimal(commission_vat_text,"Komisyon KDV","100")
            expenses=[]
            if not auto_tariff:
                expenses.extend([
                    ("Kargo",profit_decimal(shipping_text,"Kargo"),profit_decimal(shipping_vat_text,"Kargo KDV","100")),
                    ("Platform hizmet bedeli",profit_decimal(platform_text,"Platform hizmet bedeli"),profit_decimal(platform_vat_text,"Platform KDV","100")),
                ])
            expenses.extend([
                ("Fatura kesim bedeli",profit_decimal(invoice_text,"Fatura kesim bedeli"),profit_decimal(invoice_vat_text,"Fatura KDV","100")),
                ("Paketleme",profit_decimal(packing_text,"Paketleme"),profit_decimal(packing_vat_text,"Paketleme KDV","100")),
                ("Diğer giderler",profit_decimal(other_text,"Diğer giderler"),profit_decimal(other_vat_text,"Diğer KDV","100"))
            ])
            common=(int(qty),rate,amount,product_vat,commission_vat,expenses,stopaj_enabled)
        except ValueError as exc:
            st.error(str(exc))
    st.divider()
    left,right=st.columns(2)
    with left:
        st.markdown("#### Satıştan ne kalır?")
        price_text=st.text_input("Satış fiyatı (KDV dahil TL)",value=format_number(item.get(channel),2),key=key+"_price")
        if common is not None and text(price_text):
            try:
                price=profit_decimal(price_text,"Satış fiyatı","9999999999.99")
                if price>0:
                    if auto_tariff:
                        result,band=ty_profit_result(cost,price,common,bands,platform,net_basis)
                        ty_fee_caption(band,platform)
                    else:
                        result=simple_profit_result(cost,price,*common)
                    net_unit=result["conservative"]/qty
                    st.metric("İhtiyatlı net kâr / ürün",purchase_money(net_unit))
                    st.caption(f"KDV hariç satışa göre kâr oranı: %{result['margin']:.2f}")
                    if qty>1:
                        st.write("Toplam sipariş kârı:",purchase_money(result["conservative"]))
                    if result["conservative"]<0:
                        st.error("Bu satışta tahmini zarar var.")
                    simple_profit_details(result,product_vat,stopaj_enabled)
                else:
                    st.info("Pozitif satış fiyatı gir.")
            except ValueError as exc:
                st.error(str(exc))
    with right:
        st.markdown("#### Hedef kâr için kaça satmalıyım?")
        target_mode=st.radio("Hedef türü",["Net TL / ürün","Kâr oranı (%)"],horizontal=True,key=key+"_target_mode")
        target_text=st.text_input("Ürün başına hedef net kâr (TL)" if target_mode=="Net TL / ürün" else "Hedef kâr oranı (%)",
                                  value="15" if target_mode=="Net TL / ürün" else "20",
                                  key=key+"_target_"+target_mode)
        if common is not None and text(target_text):
            try:
                is_amount=target_mode=="Net TL / ürün"
                target=profit_decimal(target_text,"Hedef kâr","999999999.99" if is_amount else "99.99")
                goal_kwargs=dict(goal_unit=target if is_amount else None,goal_margin=None if is_amount else target)
                if auto_tariff:
                    suggested=ty_profit_target(cost,common,bands,platform,net_basis,**goal_kwargs)
                else:
                    suggested=simple_profit_target(cost,*common,**goal_kwargs)
                if suggested is None:
                    st.warning("Bu giderlerle seçilen hedef için geçerli satış fiyatı bulunamadı.")
                else:
                    if auto_tariff:
                        result,band=ty_profit_result(cost,suggested,common,bands,platform,net_basis)
                        ty_fee_caption(band,platform)
                    else:
                        result=simple_profit_result(cost,suggested,*common)
                    st.metric("Satılması gereken birim fiyat (KDV dahil)",purchase_money(suggested))
                    st.caption(f"Ürün başına ihtiyatlı net kâr: {purchase_money(result['conservative']/qty)} · Kâr oranı: %{result['margin']:.2f}")
                    if qty>1:
                        st.write("Toplam sipariş kârı:",purchase_money(result["conservative"]))
                    if commission_mode=="Tutar (TL)":
                        st.caption("Komisyonun yeni satış fiyatında aynı tutarda kalacağı varsayılır.")
                    simple_profit_details(result,product_vat,stopaj_enabled)
            except ValueError as exc:
                st.error(str(exc))
    st.caption("KDV dahil alış ve giderlerle hesaplanır. Pozitif KDV hariç kârdan %25 vergi karşılığı ve KDV hariç satıştan %1 stopaj ayrı olarak ayrılır (ihtiyatlı tahmin). Sonuçlar fiyatları veya stokları değiştirmez.")



STOCK_ACTORS = {"zuhal":"Zühal","murat":"Murat"}
STOCK_SOURCES = {
    "manual_in":"Manuel stok girişi","manual_out":"Manuel stok çıkışı",
    "manual_adjust":"Manuel stok düzeltme","stock":"Stok Yönetimi",
    "purchase":"Mal Alımı","count":"Depo Sayımı","excel":"Excel Aktarımı",
    "product":"Ürün Yönetimi","field_sale":"Saha Satışı"
}
STOCK_WRITE_PAGES = {
    "Stok Yönetimi":"stock","Mal Alımı":"purchase","Depo Sayımı":"count",
    "Excel Aktarımı":"excel","Ürün Yönetimi":"product"
}


def audit_scalar(data):
    if isinstance(data,list) and len(data)==1:
        data=data[0]
    if isinstance(data,str):
        try:
            return json.loads(data)
        except (ValueError,TypeError):
            return data
    return data


class StockAuditClient:
    """Explicit transaction-local actor/source parameters, no custom HTTP headers."""
    def __init__(self,client,actor,source):
        self.client=client
        self.actor=actor
        self.source=source

    def __getattr__(self,name):
        return getattr(self.client,name)

    def rpc(self,name,params=None,*args,**kwargs):
        if name=="koza_purchase_receive":
            return self.client.rpc("koza_audit_purchase_receive",
                                   {**(params or {}),"p_actor":self.actor},*args,**kwargs)
        if name=="koza_count_v2_apply":
            return self.client.rpc("koza_audit_count_apply",
                                   {**(params or {}),"p_actor":self.actor},*args,**kwargs)
        if params is None:
            return self.client.rpc(name,*args,**kwargs)
        return self.client.rpc(name,params,*args,**kwargs)

    def audited_update(self,original,fields):
        data=self.client.rpc("koza_audit_update_product",{
            "p_actor":self.actor,"p_source":self.source,"p_sku":original["sku"],
            "p_expected_stock":int(original.get("stock") or 0),
            "p_expected_updated_at":original.get("updated_at"),"p_fields":fields
        }).execute().data
        return audit_scalar(data) is True

    def audited_insert(self,rows):
        data=self.client.rpc("koza_audit_insert_products",{
            "p_actor":self.actor,"p_source":self.source,"p_rows":rows
        }).execute().data
        if audit_scalar(data)!=len(rows):
            raise RuntimeError("Yeni kayıt sayısı doğrulanamadı.")
        return len(rows)


def stock_audit_client(actor,source):
    """Safe RPC verification; setting is repeated inside every actual write."""
    if actor not in STOCK_ACTORS or source not in STOCK_SOURCES:
        raise ValueError("İşlem yapan kişi veya işlem kaynağı tanımlı değil.")
    client=get_supabase()
    checked=st.session_state.setdefault("stock_audit_rpc_verified",set())
    key=(actor,source)
    if key not in checked:
        result=audit_scalar(client.rpc("koza_stock_audit_set",{"p_actor":actor,"p_source":source}).execute().data)
        if not isinstance(result,dict) or result.get("actor")!=STOCK_ACTORS[actor] or result.get("source")!=STOCK_SOURCES[source]:
            raise ValueError("İşlem yapan kişi doğrulanamadı.")
        checked.add(key)
    return StockAuditClient(client,actor,source)



def stock_movement_frame(records):
    data=[]
    for r in records:
        stamp=pd.to_datetime(r.get("created_at"),utc=True,errors="coerce")
        local=stamp.tz_convert("Europe/Istanbul").strftime("%d.%m.%Y %H:%M:%S") if not pd.isna(stamp) else "—"
        data.append({"Tarih / Saat":local,"İşlem Yapan":r.get("actor") or "Bilinmiyor",
                     "Ürün Adı":r.get("product_name"),"Barkod":r.get("barcode"),"SKU":r.get("sku"),
                     "İşlem":r.get("operation"),"Kaynak":r.get("source"),
                     "Önceki Stok":r.get("stock_before"),"Değişim":r.get("quantity_change"),
                     "Yeni Stok":r.get("stock_after")})
    return pd.DataFrame(data)


def stock_movement_table(records):
    if not records:
        st.info("Henüz bu seçime ait stok hareketi bulunmuyor.")
        return
    st.dataframe(stock_movement_frame(records),hide_index=True,use_container_width=True,
                 column_config={
                     "Değişim":st.column_config.NumberColumn("Değişim",format="%+d"),
                     "Önceki Stok":st.column_config.NumberColumn(format="%d"),
                     "Yeni Stok":st.column_config.NumberColumn(format="%d")
                 })


def product_stock_movements(sb,product):
    with st.expander("Ürünün stok hareketleri",expanded=False):
        try:
            rows=sb.table("koza_stock_movements").select("*").eq("sku",product["sku"]).order("created_at",desc=True).order("id",desc=True).limit(200).execute().data
        except Exception:
            st.warning("Stok hareketleri okunamadı. Ürün ve alış geçmişi korunuyor.")
            return
        st.caption("Kurulumdan itibaren son 200 hareket; daha fazlası Stok Hareketleri menüsünde.")
        stock_movement_table(rows)


def stock_movements_page(sb,products):
    st.subheader("Stok Hareketleri")
    st.caption("Kurulumdan sonra değişen stoklar burada görünür. Kim bilgisi, işlem öncesi seçilen kullanıcıdır.")
    local_now=datetime.now(timezone(timedelta(hours=3))).date()
    a,b=st.columns(2)
    start=a.date_input("Başlangıç tarihi", value=local_now-timedelta(days=30),format="DD.MM.YYYY",key="movement_start")
    end=b.date_input("Bitiş tarihi",value=local_now,format="DD.MM.YYYY",key="movement_end")
    if start is None or end is None or start>end:
        st.warning("Geçerli başlangıç ve bitiş tarihi seç.")
        return
    a,b=st.columns(2)
    actor=a.selectbox("İşlem yapan",["Tümü","Zühal","Murat","Bilinmiyor"],key="movement_actor")
    source=b.selectbox("İşlem kaynağı",["Tümü",*STOCK_SOURCES.values(),"Veritabanı / diğer"],key="movement_source")
    search=st.text_input("Ürün adı, barkod veya SKU ara",key="movement_product_search").strip()
    matching=find_products(products,search) if search else []
    sku=None
    exact_known=False
    if search:
        ids={r["sku"]:r for r in matching}
        exact=[r for r in matching if r["sku"].casefold()==search.casefold() or normalized_barcode(r.get("barcode"))==normalized_barcode(search)]
        if len(exact)==1:
            sku=exact[0]["sku"]
        elif ids:
            sku=st.selectbox("Ürün seç",list(ids),format_func=lambda x:f"{ids[x]['name']} | {ids[x]['barcode']} | {x}",key="movement_pick_"+search)
        else:
            exact_known=True
    tz=timezone(timedelta(hours=3))
    begin=datetime.combine(start,datetime.min.time(),tzinfo=tz).isoformat()
    finish=datetime.combine(end+timedelta(days=1),datetime.min.time(),tzinfo=tz).isoformat()
    try:
        # Filters are applied before limiting results. No destructive operations.
        rows=[]
        offset=0
        limit=2000
        while offset<limit:
            q=sb.table("koza_stock_movements").select("*").gte("created_at",begin).lt("created_at",finish)
            if actor!="Tümü":
                q=q.eq("actor",actor)
            if source!="Tümü":
                q=q.eq("source",source)
            if sku:
                q=q.eq("sku",sku)
            elif exact_known:
                # An old/deleted SKU or barcode is still searchable by exact value.
                if re.fullmatch(r"KD-\d+",search,re.IGNORECASE):
                    q=q.eq("sku",search.upper())
                else:
                    q=q.eq("barcode",normalized_barcode(search))
            page=q.order("created_at",desc=True).order("id",desc=True).range(offset,offset+499).execute().data
            rows.extend(page)
            if len(page)<500:
                break
            offset+=500
    except Exception:
        st.error("Stok hareketleri açılamadı. SQL kurulumunu veya bağlantıyı kontrol et.")
        return
    if len(rows)>=limit:
        st.warning("Son 2.000 hareket gösteriliyor. Daha eski hareketler için tarih aralığını daralt.")
    a,b,c=st.columns(3)
    a.metric("Hareket sayısı",len(rows))
    b.metric("Toplam giriş",sum(max(int(r["quantity_change"]),0) for r in rows))
    c.metric("Toplam çıkış",sum(max(-int(r["quantity_change"]),0) for r in rows))
    stock_movement_table(rows)
    if rows:
        st.download_button("Gösterilen stok hareketlerini CSV indir",
                           stock_movement_frame(rows).to_csv(index=False).encode("utf-8-sig"),
                           "koza_stok_hareketleri.csv",mime="text/csv")


# Saha siparişleri: sipariş kaydı stok değiştirmez; yalnız fatura onayı işlemsel stok çıkışı yapar.
FIELD_ORDERS = "koza_field_orders"
FIELD_CUSTOMERS = "koza_field_customers"
FIELD_BRANCHES = "koza_field_branches"
FIELD_STATUS = {"pending": "Fatura bekliyor", "invoiced": "Faturalandı", "cancelled": "İptal"}
FIELD_HEADER = ("id,customer,created_by,created_at,note,payment_note,status,lines,gross_total,"
                "invoice_no,invoice_date,invoiced_at,invoiced_by,cancelled_at,cancelled_by,branch_id,branch_name,branch_address")
FIELD_SAFE_ERRORS = {
    "Sipariş bilgileri geçersiz.", "Sipariş satırı gerekli.", "Sipariş 1-200 ürün içermelidir.",
    "Sipariş kimliği başka bir kayıtla kullanılmış.", "Geçersiz ürün, adet veya satış fiyatı.",
    "Aynı ürünü tek satırda birleştirin.", "Ürün bilgisi değişti. Sipariş satırını yeniden ekleyin.",
    "Geçerli fatura numarası ve tarihi zorunludur.", "Sipariş bulunamadı.",
    "Bu sipariş önceden faturalanmış.", "İptal edilen sipariş faturalanamaz.",
    "Bu fatura numarası başka bir siparişte kullanılmış.",
    "Ürün barkodu, KDV veya SKU değişmiş; stok değiştirilmedi.",
    "Stok yetersiz; siparişin hiçbir stoğu düşürülmedi.",
    "İşlem yapan kişi geçersiz.", "Faturalanmış sipariş buradan iptal edilemez.",
    "Şube bilgileri geçersiz.", "Müşteri bulunamadı.", "Şube başka bir firmaya ait.",
    "Bu şube aynı firmada zaten kayıtlı.", "Şube seçimi geçersiz.", "Bu müşteri için şube seçilmelidir.",
}


def field_error(exc):
    msg = getattr(exc, "message", None)
    return msg if msg in FIELD_SAFE_ERRORS else None


def field_amount(value):
    return Decimal(str(value or 0))


def field_draft_table(lines, rows, saved=False):
    lookup = {r["sku"]: r for r in rows}
    result = []
    for line in lines:
        current = lookup.get(line["sku"])
        stock = int(current.get("stock") or 0) if current else None
        cost = field_amount(line.get("cost_snapshot") if saved else (current or {}).get("cost"))
        qty = int(line["quantity"])
        price = field_amount(line["unit_gross"])
        result.append({
            "Ürün": line.get("product_name") or line.get("name") or line["sku"],
            "Barkod": line.get("barcode"), "Adet": qty,
            "Birim satış (KDV dahil)": float(price), "Satış toplamı": float(qty * price),
            "Birim alış (KDV dahil)": float(cost),
            "Güncel merkez stok": stock, "Stok durumu": "Yeterli" if stock is not None and stock >= qty else "Kontrol et",
        })
    return result


def field_summary(lines, rows, saved=False):
    preview = field_draft_table(lines, rows, saved)
    total = sum((field_amount(l["unit_gross"]) * int(l["quantity"]) for l in lines), Decimal("0"))
    costs = sum((field_amount(r["Birim alış (KDV dahil)"]) * r["Adet"] for r in preview), Decimal("0"))
    a, b = st.columns(2)
    a.metric("Toplam adet", sum(int(l["quantity"]) for l in lines))
    b.metric("Sipariş toplamı (KDV dahil)", purchase_money(total))
    st.caption(f"Alış-satış farkı (gider ve vergi öncesi, KDV dahil): {purchase_money(total - costs)}")
    if preview:
        st.dataframe(pd.DataFrame(preview), hide_index=True, use_container_width=True)
    return preview


def field_branch_rows(sb, customer):
    if not customer:
        return []
    return sb.table(FIELD_BRANCHES).select("id,customer,name,address").eq(
        "customer", customer).order("name").limit(1000).execute().data


def field_find_products(rows, query):
    query = query.strip()
    if not query:
        return []
    code = normalized_barcode(query)
    # Dört haneli aramada yalnız barkodun son dört rakamını eşleştir.
    # Baştaki sıfırlar korunur; birden fazla eşleşme varsa seçim kullanıcıya bırakılır.
    if re.fullmatch(r"[0-9]{4}", code):
        return [r for r in rows if normalized_barcode(r.get("barcode")).endswith(code)]
    exact = [r for r in rows if normalized_barcode(r.get("barcode")) == code
             or str(r.get("sku") or "").casefold() == query.casefold()]
    return exact or find_products(rows, query)


def field_branch_label(order):
    return order.get("branch_name") or "Şube belirtilmemiş"


def field_branch_management(sb, actor):
    if not actor:
        st.warning("Şube eklemek veya düzenlemek için soldan işlem yapan kişiyi seç.")
        return
    try:
        customers = sb.table(FIELD_CUSTOMERS).select("name").order("name").limit(1000).execute().data
    except Exception:
        st.error("Müşteri listesi okunamadı.")
        return
    names = [r["name"] for r in customers]
    if not names:
        st.info("Henüz müşteri bulunmuyor.")
        return
    customer = st.selectbox("Ana müşteri", names, key="field_branch_manage_customer")
    try:
        branches = field_branch_rows(sb, customer)
    except Exception:
        st.error("Şube listesi okunamadı. Şube Yönetimi SQL kurulumunu kontrol et.")
        return
    if branches:
        st.dataframe(pd.DataFrame([{"Şube / teslimat noktası": b["name"], "Teslimat adresi": b.get("address") or "—"} for b in branches]),
                     hide_index=True, use_container_width=True)
    else:
        st.info("Bu müşteri için şube kaydı yok.")
    lookup = {b["id"]: b for b in branches}
    chosen = st.selectbox("Şube işlemi", ["__new__", *lookup], key="field_branch_edit_" + customer,
                          format_func=lambda k: "+ Yeni şube ekle" if k == "__new__" else lookup[k]["name"])
    data = lookup.get(chosen, {})
    if chosen == "__new__":
        new_key = "field_branch_new_id_" + customer
        if new_key not in st.session_state:
            st.session_state[new_key] = str(uuid.uuid4())
        branch_id = st.session_state[new_key]
    else:
        branch_id = chosen
    with st.form("field_branch_form_" + branch_id):
        name = st.text_input("Şube adı", value=data.get("name") or "", max_chars=120)
        address = st.text_area("Teslimat adresi (isteğe bağlı)", value=data.get("address") or "", max_chars=1000)
        if st.form_submit_button("Şubeyi kaydet", type="primary"):
            if not name.strip():
                st.error("Şube adı zorunludur.")
            else:
                try:
                    result = audit_scalar(sb.rpc("koza_field_branch_save", {
                        "p_id": branch_id, "p_customer": customer, "p_name": name.strip(), "p_address": address.strip(),
                    }).execute().data)
                    if not isinstance(result, dict) or result.get("id") != branch_id:
                        raise RuntimeError("Kayıt doğrulanamadı.")
                    if chosen == "__new__":
                        st.session_state.pop(new_key, None)
                    st.session_state["field_notice"] = "Şube kaydedildi. Önceki siparişler ve stoklar değişmedi."
                    st.rerun()
                except Exception as exc:
                    st.error(field_error(exc) or "Şube kaydı doğrulanamadı. Listeyi kontrol et ve gerekirse yeniden dene.")
    st.caption("Şube adı ve adresi güncellenirse yeni siparişlere yansır; kayıtlı siparişlerin eski bilgileri korunur.")


def field_save_pending(sb):
    payload = st.session_state.get("field_pending")
    if not payload:
        return
    try:
        rpc = "koza_field_order_save_v2" if "p_branch_id" in payload else "koza_field_order_save"
        result = audit_scalar(sb.rpc(rpc, payload).execute().data)
        if not isinstance(result, dict) or result.get("id") != payload["p_id"]:
            raise RuntimeError("Sipariş sonucu doğrulanamadı.")
        st.session_state.pop("field_pending", None)
        st.session_state.pop("field_draft", None)
        st.session_state.pop("field_draft_id", None)
        st.session_state["field_notice"] = "Sipariş kaydedildi. Stok değişmedi."
        st.session_state["field_open_history"] = True
        st.rerun()
    except Exception as exc:
        msg = field_error(exc)
        if msg:
            st.session_state.pop("field_pending", None)
            st.error(msg)
        else:
            st.warning("Siparişin kayıt sonucu doğrulanamadı. Aynı kayıt kimliğiyle tekrar kontrol edebilirsin.")


def field_new_order(sb, rows, actor):
    if not actor:
        st.warning("Yeni sipariş almak için soldan işlem yapan kişiyi seç: Murat veya Zühal.")
        return
    if st.session_state.get("field_pending"):
        st.warning("Önceki kaydın sonucu doğrulanamadı. Sipariş iki kez kaydedilmez; önce aynı kaydı kontrol et.")
        if st.button("Sipariş kaydını doğrula / yeniden dene", type="primary", key="field_retry"):
            field_save_pending(sb)
        return
    if "field_draft_id" not in st.session_state:
        st.session_state["field_draft_id"] = str(uuid.uuid4())
        st.session_state["field_draft"] = []
    did = st.session_state["field_draft_id"]
    lines = st.session_state["field_draft"]
    try:
        customers = sb.table(FIELD_CUSTOMERS).select("name").order("name").limit(1000).execute().data
    except Exception:
        st.error("Müşteri listesi okunamadı. Saha Siparişleri SQL kurulumunu kontrol edin.")
        return
    names = [r["name"] for r in customers]
    selected = st.selectbox("Müşteri / Firma", ["", *names, "__new__"], key="field_customer_" + did,
                            format_func=lambda v: "Müşteri seç" if not v else ("+ Yeni müşteri" if v == "__new__" else v))
    customer = st.text_input("Yeni müşteri unvanı", key="field_newcustomer_" + did, max_chars=250).strip() if selected == "__new__" else selected
    try:
        branches = field_branch_rows(sb, customer)
    except Exception:
        st.error("Şube listesi okunamadı. Şube Yönetimi SQL kurulumunu kontrol et.")
        return
    branch_lookup = {b["id"]: b for b in branches}
    branch_id = None
    if branches:
        branch_id = st.selectbox("Şube / teslimat noktası (zorunlu)", ["", *branch_lookup],
                                 key="field_branch_" + did + "_" + customer,
                                 format_func=lambda k: "Şube seç" if not k else branch_lookup[k]["name"]) or None
        address = branch_lookup.get(branch_id, {}).get("address")
        if address:
            st.caption("Teslimat adresi: " + address)
    note = st.text_area("Sipariş notu", key="field_note_" + did, max_chars=4000)
    payment_note = st.text_input("Ödeme bilgisi / notu (isteğe bağlı)", placeholder="Peşin, vadeli, banka, vb.",
                                 key="field_payment_" + did, max_chars=500)
    st.markdown("#### Ürün ekle")
    stock_camera_input("field")
    search = st.text_input("Barkod, son 4 rakamı, ürün adı veya SKU", key="field_barcode",
                           placeholder="Örn. 5727").strip()
    found = field_find_products(rows, search)
    if search and not found:
        st.warning("Ürün bulunamadı.")
    if not search:
        st.caption("Barkodun son 4 rakamını yazabilir, tam barkodu okutabilir veya ürün adıyla arayabilirsin.")
    if found:
        if len(found) > 1:
            st.caption(f"{len(found)} ürün eşleşti. Doğru ürünü seç.")
            products_by_sku = {r["sku"]: r for r in found}
            pick = st.selectbox("Ürün seç", ["", *products_by_sku],
                                key="field_product_multi_" + did + "_" + search,
                                format_func=lambda sku: "Ürün seç" if not sku else
                                f"{products_by_sku[sku]['name']} | {products_by_sku[sku].get('barcode') or '—'} | {sku}")
            item = products_by_sku.get(pick)
        else:
            item = pick_product(found, "field_product_" + did + "_" + search)
        if item:
            existing = next((l for l in lines if l["sku"] == item["sku"]), None)
            a, b = st.columns(2)
            a.metric("Güncel merkez stok", int(item.get("stock") or 0))
            b.metric("Birim alış (KDV dahil)", purchase_money(item.get("cost") or 0,3))
            with st.form("field_line_" + did + "_" + item["sku"], clear_on_submit=True):
                qty = st.number_input("Sipariş adedi", min_value=1, max_value=INT_MAX,
                                      value=int(existing["quantity"]) if existing else 1, step=1)
                unit = st.text_input("Birim satış fiyatı (KDV dahil TL)", value=str(existing["unit_gross"]).replace(".", ",") if existing else "",
                                     placeholder="Örnek: 150,00")
                if st.form_submit_button("Ürün adedini / fiyatını güncelle" if existing else "Siparişe ekle"):
                    try:
                        price = parse_number(unit, "trendyol")
                        if price <= 0:
                            raise ValueError("Satış fiyatı sıfırdan büyük olmalıdır.")
                        if not existing and len(lines) >= 200:
                            raise ValueError("Bir siparişte en fazla 200 farklı ürün olabilir.")
                        if item.get("vat") is None:
                            raise ValueError("Ürünün KDV oranı tanımlı değil.")
                        entry = {"sku": item["sku"], "barcode": item.get("barcode"), "name": item["name"],
                                 "quantity": int(qty), "unit_gross": format_number(price, 2)}
                        st.session_state["field_draft"] = [entry if l["sku"] == item["sku"] else l for l in lines] if existing else lines + [entry]
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
    st.divider()
    st.markdown("#### Siparişteki ürünler")
    if not lines:
        st.info("Henüz siparişe ürün eklenmedi.")
        return
    preview = field_summary(lines, rows)
    if any(r["Stok durumu"] != "Yeterli" for r in preview):
        st.warning("Bazı adetler güncel stoktan fazla veya ürün artık aktif değil. Sipariş kaydedilebilir; faturalama stok yeterli olmadan yapılamaz.")
    choice = st.selectbox("Kaldırılacak ürün", [l["sku"] for l in lines],
                          format_func=lambda sku: next(l["name"] for l in lines if l["sku"] == sku),
                          key="field_remove_" + did)
    if st.button("Seçili ürünü kaldır", key="field_remove_click"):
        st.session_state["field_draft"] = [l for l in lines if l["sku"] != choice]
        st.rerun()
    with st.form("field_save_" + did):
        st.write("Müşteri:", customer or "Seçilmedi")
        if branches:
            st.write("Şube:", branch_lookup.get(branch_id, {}).get("name", "Seçilmedi"))
        confirm = st.checkbox("Müşteriyi, varsa şubeyi, adetleri ve KDV dahil satış fiyatlarını kontrol ettim.")
        if st.form_submit_button("Siparişi kaydet (stok düşmez)", type="primary"):
            if not customer or not confirm or (branches and not branch_id):
                st.error("Müşteriyi, varsa şubesini seç ve siparişi onayla.")
            else:
                st.session_state["field_pending"] = {"p_id": did, "p_actor": actor, "p_customer": customer, "p_branch_id": branch_id,
                    "p_note": note, "p_payment_note": payment_note,
                    "p_lines": [{k: l[k] for k in ("sku", "barcode", "quantity", "unit_gross")} for l in lines]}
                field_save_pending(sb)


def field_order_history(sb, rows, actor):
    filter_label = st.radio("Durum", ["Fatura bekliyor", "Faturalandı", "İptal", "Tümü"], horizontal=True, key="field_status_filter")
    try:
        customers = sb.table(FIELD_CUSTOMERS).select("name").order("name").limit(1000).execute().data
        customer_filter = st.selectbox("Müşteri", ["", *[r["name"] for r in customers]],
                                       key="field_history_customer", format_func=lambda k: k or "Tüm müşteriler")
        branch_filter = ""
        if customer_filter:
            branches = field_branch_rows(sb, customer_filter)
            branch_lookup = {b["id"]: b for b in branches}
            if branches:
                branch_filter = st.selectbox("Şube", ["", *branch_lookup, "__none__"],
                                             key="field_history_branch_" + customer_filter,
                                             format_func=lambda k: "Tüm şubeler" if not k else
                                             ("Şube belirtilmemiş" if k == "__none__" else branch_lookup[k]["name"]))
        q = sb.table(FIELD_ORDERS).select(FIELD_HEADER)
        if customer_filter:
            q = q.eq("customer", customer_filter)
        if branch_filter == "__none__":
            q = q.is_("branch_id", "null")
        elif branch_filter:
            q = q.eq("branch_id", branch_filter)
        for key, label in FIELD_STATUS.items():
            if filter_label == label:
                q = q.eq("status", key)
        orders = q.order("created_at", desc=True).order("id").limit(200).execute().data
    except Exception:
        st.warning("Sipariş kayıtları okunamadı. Saha Siparişleri SQL kurulumunu kontrol edin.")
        return
    search = st.text_input("Müşteri, şube, sipariş veya fatura ara", key="field_history_search").strip().casefold()
    orders = [o for o in orders if not search or any(search in str(o.get(k) or "").casefold() for k in ("customer", "branch_name", "id", "invoice_no"))]
    st.caption("Seçilen müşteri, şube ve duruma göre son 200 kayıt. Tüm kullanıcılar aynı siparişleri görür.")
    if not orders:
        st.info("Bu seçime ait sipariş bulunmuyor.")
        return
    a, b = st.columns(2)
    a.metric("Sipariş sayısı", len(orders))
    b.metric("Toplam tutar", purchase_money(sum((field_amount(o["gross_total"]) for o in orders), Decimal("0"))))
    st.dataframe(pd.DataFrame([{
        "Sipariş": o["id"][:8].upper(), "Müşteri": o["customer"], "Şube": field_branch_label(o),
        "Alan kişi": STOCK_ACTORS.get(o["created_by"], "—"),
        "Durum": FIELD_STATUS.get(o["status"], "—"),
        "Toplam (TL)": float(o["gross_total"]), "Fatura no": o.get("invoice_no") or "",
    } for o in orders]), hide_index=True, use_container_width=True)
    lookup = {o["id"]: o for o in orders}
    selected = st.selectbox("Siparişi aç", list(lookup), format_func=lambda i: f"{i[:8].upper()} | {lookup[i]['customer']} | {field_branch_label(lookup[i])} | {purchase_money(lookup[i]['gross_total'])}",
                            key="field_history_pick_" + filter_label)
    order = lookup[selected]
    st.markdown("#### " + order["customer"])
    st.write("Şube / teslimat noktası:", field_branch_label(order))
    if order.get("branch_address"):
        st.write("Teslimat adresi:", order["branch_address"])
    stamp = pd.to_datetime(order.get("created_at"), utc=True, errors="coerce")
    if not pd.isna(stamp):
        st.caption("Sipariş tarihi: " + stamp.tz_convert("Europe/Istanbul").strftime("%d.%m.%Y %H:%M"))
    st.write("Siparişi alan:", STOCK_ACTORS.get(order["created_by"], "—"))
    if order.get("note"):
        st.write("Not:", order["note"])
    if order.get("payment_note"):
        st.write("Ödeme bilgisi:", order["payment_note"])
    preview = field_summary(order["lines"], rows, saved=True)
    if order["status"] == "invoiced":
        st.success(f"Fatura: {order['invoice_no']} · {order['invoice_date']} · {STOCK_ACTORS.get(order['invoiced_by'], '—')}. Stok çıkışı kayıtlı.")
        return
    if order["status"] == "cancelled":
        st.info("Sipariş iptal edilmiş; stok değişmedi.")
        return
    if not actor:
        st.info("Faturalama veya iptal için soldan işlem yapan kişiyi seç.")
        return
    enough = all(r["Stok durumu"] == "Yeterli" for r in preview)
    if not enough:
        st.warning("Güncel stok yetersiz veya ürün değişmiş. Önce ürünleri kontrol et; stok eksiye düşmez.")
    st.markdown("#### Fatura kesildikten sonra")
    st.caption("Faturayı Bizim Hesap'ta normal şekilde kes. Bu ekran fatura oluşturmaz; kesilmiş faturanın numarasını kaydedip merkez stoku düşürür. Pazaryerleri şimdilik güncellenmez.")
    with st.form("field_invoice_" + selected):
        invoice_no = st.text_input("Kesilmiş fatura numarası", max_chars=120)
        invoice_date = st.date_input("Fatura tarihi", value=datetime.now(ORDER_TZ).date(),
                                     max_value=datetime.now(ORDER_TZ).date(), format="DD.MM.YYYY")
        confirm = st.checkbox("Fatura gerçekten kesildi; ürün ve adetler doğru. Merkez stoktan düşmeyi onaylıyorum.")
        if st.form_submit_button("Faturayı kaydet ve stoktan düş", type="primary", disabled=not enough):
            if not invoice_no.strip() or invoice_date is None or not confirm:
                st.error("Fatura numarası, tarihi ve onay zorunludur.")
            else:
                try:
                    result = audit_scalar(sb.rpc("koza_field_order_invoice", {"p_id": selected, "p_actor": actor,
                        "p_invoice_no": invoice_no.strip(), "p_invoice_date": invoice_date.isoformat()}).execute().data)
                    if not isinstance(result, dict) or result.get("status") != "invoiced" or result.get("id") != selected:
                        raise RuntimeError("Sonuç doğrulanamadı.")
                    st.session_state["field_notice"] = "Fatura kaydedildi; merkez stok çıkışı bir kez işlendi."
                    st.rerun()
                except Exception as exc:
                    st.error(field_error(exc) or "Faturalama sonucu doğrulanamadı. Siparişin durumunu yenile; tekrar işlemden önce kontrol et.")
    with st.expander("Bekleyen siparişi iptal et"):
        confirm_cancel = st.checkbox("Bu siparişi iptal etmek istiyorum (stok değişmez).", key="field_cancel_confirm_" + selected)
        if st.button("Siparişi iptal et", disabled=not confirm_cancel, key="field_cancel_" + selected):
            try:
                result = audit_scalar(sb.rpc("koza_field_order_cancel", {"p_id": selected, "p_actor": actor}).execute().data)
                if not isinstance(result, dict) or result.get("status") != "cancelled" or result.get("id") != selected:
                    raise RuntimeError("Sonuç doğrulanamadı.")
                st.session_state["field_notice"] = "Sipariş iptal edildi. Stok değişmedi."
                st.rerun()
            except Exception as exc:
                st.error(field_error(exc) or "İptal sonucu doğrulanamadı. Sipariş durumunu yenileyip kontrol et.")


def field_orders_page(sb, rows, actor):
    st.subheader("Saha Siparişleri / Toptan Satış")
    st.info("Sipariş alınca stok düşmez veya rezerve edilmez. Yalnız fatura kesildiğinde onayla; stok çıkışı o zaman gerçekleşir.")
    if st.session_state.get("field_notice"):
        st.success(st.session_state.pop("field_notice"))
    if st.session_state.pop("field_open_history", False):
        st.session_state["field_mode"] = "Kayıtlı Siparişler"
    mode = st.radio("Saha siparişleri", ["Yeni Sipariş", "Kayıtlı Siparişler", "Şube Yönetimi"], horizontal=True, key="field_mode")
    if mode == "Yeni Sipariş":
        field_new_order(sb, rows, actor)
    elif mode == "Kayıtlı Siparişler":
        field_order_history(sb, rows, actor)
    else:
        field_branch_management(sb, actor)


# Hepsiburada SIT bağlantısı: okuma ve onaylı tek test siparişi, sabit SIT adresleri.
# Test sayfası merkez depo, canlı pazaryeri ve Supabase'e hiçbir veri yazmaz.
HB_TEST_ENDPOINTS = {
    "listings": "https://listing-external-sit.hepsiburada.com/listings/merchantid/",
    "orders": "https://oms-external-sit.hepsiburada.com/orders/merchantid/",
}


def hb_test_config():
    try:
        merchant_id = str(st.secrets["HEPSIBURADA_TEST_MERCHANT_ID"]).strip()
        secret_key = str(st.secrets["HEPSIBURADA_TEST_SECRET_KEY"]).strip()
        user_agent = str(st.secrets["HEPSIBURADA_TEST_USER_AGENT"]).strip()
    except Exception:
        raise ValueError("Streamlit Secrets bölümünde üç Hepsiburada test bilgisi tanımlı olmalıdır.") from None
    try:
        merchant_id = str(uuid.UUID(merchant_id))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Hepsiburada test Merchant ID geçerli bir kimlik değil. Secrets bölümünü kontrol et.") from None
    if not secret_key or secret_key == "BURAYA_SECRET_KEY" or any(c in secret_key for c in "\r\n"):
        raise ValueError("Hepsiburada test Secret Key eksik veya geçersiz.")
    if user_agent != "kozadukkan_dev":
        raise ValueError("Hepsiburada test User-Agent kozadukkan_dev olmalıdır.")
    return merchant_id, secret_key, user_agent


def hb_test_get(kind, offset=0, limit=20):
    if kind not in HB_TEST_ENDPOINTS:
        raise ValueError("Desteklenmeyen test sorgusu.")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0 or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise ValueError("Geçersiz sayfalama.")
    merchant_id, secret_key, user_agent = hb_test_config()
    token = base64.b64encode((merchant_id + ":" + secret_key).encode("utf-8")).decode("ascii")
    url = HB_TEST_ENDPOINTS[kind] + merchant_id + "?" + urlencode({"offset": offset, "limit": limit})
    req = Request(url, method="GET", headers={
        "Authorization": "Basic " + token,
        "User-Agent": user_agent,
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    try:
        # Basic Auth başlığı yönlendirmelerle başka adreslere taşınmasın.
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError("Test yanıtı çok büyük. Daha küçük bir sayfa seç.")
            data = json.loads(raw)
        return data
    except HTTPError as exc:
        code = exc.code
        messages = {
            400: "Test isteği kabul edilmedi. Sayfalama ve hesap ayarlarını kontrol et.",
            401: "Test Merchant ID veya Secret Key kabul edilmedi. Secrets bilgilerini kontrol et.",
            403: "Test hesabının bu servise erişim izni yok. Hepsiburada yetkisini kontrol et.",
            404: "Test hesabı veya sorgulanan servis bulunamadı.",
            429: "İstek sınırına ulaşıldı. Biraz bekle ve yeniden dene.",
        }
        raise ValueError(f"HTTP {code}: " + messages.get(code, "Test servisi isteği tamamlayamadı.")) from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("Hepsiburada test bağlantısı kurulamadı veya zaman aşımına uğradı.") from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("Hepsiburada test servisi geçerli JSON yanıtı döndürmedi.") from None


def hb_test_field(record, *keys):
    if not isinstance(record, dict):
        return None
    lowered = {str(k).casefold(): v for k, v in record.items()}
    for name in keys:
        value = lowered.get(name.casefold())
        if value is not None and value != "":
            return value
    return None


def hb_test_scalar(record, *keys):
    value = hb_test_field(record, *keys)
    if isinstance(value, (str, int, float, bool)):
        return value
    return None


def hb_test_count(payload):
    count = hb_test_scalar(payload, "totalCount", "totalElements", "total")
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        return count
    if isinstance(count, str) and count.isdigit():
        return int(count)
    return None


def hb_test_extract(payload, kind):
    if kind not in HB_TEST_ENDPOINTS:
        raise ValueError("Desteklenmeyen test sorgusu.")
    # Yalnız açıkça liste olarak dönen veriyi kabul et. 200 ile dönen hata
    # mesajlarını başarılı boş liste olarak göstermeyelim.
    if isinstance(payload, list):
        return payload, None
    if not isinstance(payload, dict):
        raise ValueError("Test yanıtı beklenen liste biçiminde değil.")
    keys = ("listings", "items", "content", "data", "result") if kind == "listings" else ("items", "orders", "content", "data", "result")
    for key in keys:
        value = hb_test_field(payload, key)
        if isinstance(value, list):
            return value, hb_test_count(payload)
        if isinstance(value, dict):
            for inner_key in keys:
                inner = hb_test_field(value, inner_key)
                if isinstance(inner, list):
                    total = hb_test_count(payload)
                    return inner, total if total is not None else hb_test_count(value)
    raise ValueError("Test servisi beklenen liste alanını döndürmedi. Ham yanıt güvenlik nedeniyle gösterilmedi.")


def hb_test_price(record):
    value = hb_test_field(record, "price", "unitPrice", "totalPrice")
    if isinstance(value, dict):
        value = hb_test_scalar(value, "amount", "value")
    return value if isinstance(value, (str, int, float)) and not isinstance(value, bool) else None


def hb_test_listing_rows(items):
    result = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Test envanterinde beklenmeyen kayıt biçimi var.")
        result.append({
            "HB SKU": hb_test_scalar(item, "hepsiburadaSku", "hbSku"),
            "Satıcı SKU": hb_test_scalar(item, "merchantSku", "sellerSku"),
            "Ürün adı": hb_test_scalar(item, "productName", "name", "title"),
            "Test stoku": hb_test_scalar(item, "availableStock", "stock", "stockQuantity"),
            "Test fiyatı (TL)": hb_test_price(item),
            "Durum": hb_test_scalar(item, "isSalable", "salable", "status"),
        })
    return result


def hb_test_order_rows(items):
    result = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Test siparişinde beklenmeyen kayıt biçimi var.")
        nested = hb_test_field(item, "items", "orderItems", "lines")
        lines = nested if isinstance(nested, list) and nested else [item]
        for line in lines:
            if not isinstance(line, dict):
                raise ValueError("Test sipariş satırı beklenen biçimde değil.")
            result.append({
                "Sipariş no": hb_test_scalar(line, "orderNumber", "orderNo") or hb_test_scalar(item, "orderNumber", "orderNo"),
                "Satır ID": hb_test_scalar(line, "id", "lineItemId", "orderLineItemId"),
                "HB SKU": hb_test_scalar(line, "sku", "hepsiburadaSku", "hbSku"),
                "Satıcı SKU": hb_test_scalar(line, "merchantSku", "sellerSku"),
                "Ürün adı": hb_test_scalar(line, "productName", "name"),
                "Adet": hb_test_scalar(line, "quantity", "qty"),
                "Durum": hb_test_scalar(line, "status", "orderStatus") or hb_test_scalar(item, "status", "orderStatus"),
                "Sipariş tarihi": hb_test_scalar(line, "orderDate", "createdDate") or hb_test_scalar(item, "orderDate", "createdDate"),
            })
    # Adres, alıcı adı, telefon, e-posta, kimlik ve diğer müşteri verileri
    # tabloya veya oturum belleğine aktarılmaz.
    return result


# Resmi test-only endpoint: bu adresin canlı karşılığı kullanılmaz.
HB_TEST_CREATE_URL = "https://oms-stub-external-sit.hepsiburada.com/orders/merchantId/"
HB_TEST_SAMPLE_SKU = "HBV000010LBTD"


def hb_test_create_payload(merchant_id, sku, order_number):
    if not isinstance(order_number, str) or not re.fullmatch(r"[0-9]{9}", order_number):
        raise ValueError("Test sipariş numarası geçersiz.")
    if sku != HB_TEST_SAMPLE_SKU:
        raise ValueError("Yalnızca seçilen Hepsiburada test ürünü kullanılabilir.")
    # Bunlar gerçek müşteri bilgileri değil; resmi SIT örnek çağrı alanlarıdır.
    return {
        "OrderNumber": order_number,
        "OrderDate": datetime.now(timezone(timedelta(hours=3))).strftime("%Y-%m-%dT%H:%M:%S"),
        "Customer": {"CustomerId": str(uuid.uuid4()), "Name": "Test User"},
        "DeliveryAddress": {
            "AddressId": str(uuid.uuid4()),
            "Name": "Hepsiburada Office",
            "AddressDetail": "Test siparisi - gercek sevkiyat yok",
            "Email": "customer@hepsiburada.com.tr",
            "CountryCode": "TR", "PhoneNumber": "902822613231",
            "Town": "Sisli", "District": "Kustepe", "City": "Istanbul",
        },
        "LineItems": [{
            "Sku": sku, "MerchantId": merchant_id, "Quantity": 1,
            "Price": {"Amount": 100, "Currency": "TRY"}, "Vat": 0,
            "TotalPrice": {"Amount": 100, "Currency": "TRY"},
            "CargoCompanyId": 1, "DeliveryOptionId": 1,
        }],
    }


def hb_test_create_order(order_number):
    merchant_id, secret_key, user_agent = hb_test_config()
    # Test envanterinden doğrulamadan sipariş oluşturma.
    items, _ = hb_test_extract(hb_test_get("listings", 0, 50), "listings")
    if not any(r.get("HB SKU") == HB_TEST_SAMPLE_SKU for r in hb_test_listing_rows(items)):
        raise ValueError("Seçilen test ürünü test envanterinde bulunamadı. Sipariş gönderilmedi.")
    payload = hb_test_create_payload(merchant_id, HB_TEST_SAMPLE_SKU, order_number)
    token = base64.b64encode((merchant_id + ":" + secret_key).encode("utf-8")).decode("ascii")
    req = Request(HB_TEST_CREATE_URL + merchant_id, method="POST",
                  data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={
                      "Authorization": "Basic " + token,
                      "User-Agent": user_agent,
                      "Accept": "application/json",
                      "Content-Type": "application/json",
                  })
    try:
        # Tek çağrı; yönlendirme ve otomatik tekrar yok.
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            status = int(response.status)
            if not 200 <= status < 300:
                raise ValueError(f"Test servisi HTTP {status} döndürdü. Sipariş durumunu listeden kontrol et.")
            return status
    except HTTPError as exc:
        raise ValueError(f"Test siparişi isteği HTTP {int(exc.code)} döndürdü. Tekrar göndermeden test siparişlerini kontrol et.") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("Test isteğinin sonucu belirsiz. Yeniden göndermeden sipariş numarasını test listesinde kontrol et.") from None


def hb_test_create_panel():
    st.subheader("Test siparişi oluştur")
    st.warning("Yalnızca Hepsiburada SIT test hesabına 1 örnek sipariş gönderilir. Canlı mağaza, merkez depo ve fatura etkilenmez.")
    if "hb_create_number" not in st.session_state:
        st.session_state["hb_create_number"] = str(100000000 + uuid.uuid4().int % 900000000)
    order_number = st.session_state["hb_create_number"]
    st.write("Test sipariş no: " + order_number)
    st.write("HB SKU: " + HB_TEST_SAMPLE_SKU + " · Adet: 1 · Test tutarı: 100,00 TL")
    attempted = st.session_state.get("hb_create_attempted", False)
    if attempted:
        if st.session_state.get("hb_create_status"):
            st.success(f"Test isteği HTTP {st.session_state['hb_create_status']} ile kabul edildi. Oluştuğunu test sipariş listesinde doğrula.")
        else:
            st.warning("Bu test siparişi için istek sonucu doğrulanmadı. Yeniden gönderme kapalı; test listesinde kontrol et.")
        if st.session_state.get("hb_create_error"):
            st.warning(st.session_state["hb_create_error"])
        if st.button("Test siparişini listeden doğrula", key="hb_create_verify"):
            with st.spinner("Test siparişleri sorgulanıyor..."):
                try:
                    items, _ = hb_test_extract(hb_test_get("orders", 0, 50), "orders")
                    matches = [r for r in hb_test_order_rows(items)
                               if hb_test_order_key(r.get("Sipariş no")) == hb_test_order_key(order_number)]
                    if matches:
                        st.success("Test siparişi Hepsiburada API listesinden doğrulandı.")
                        st.dataframe(pd.DataFrame(matches), hide_index=True, use_container_width=True)
                    else:
                        st.warning("İlk 50 test kaydında sipariş henüz bulunamadı. Daha sonra tekrar doğrula; yeni sipariş gönderme.")
                except ValueError as exc:
                    st.error(str(exc))
                except Exception:
                    st.error("Test sipariş listesi doğrulanamadı.")
        st.caption("Bu oturumda ikinci POST gönderilmez.")
        return
    confirm = st.checkbox("Yalnızca SIT test hesabında 1 adet test siparişi oluşturmayı onaylıyorum.", key="hb_create_confirm")
    if st.button("Test siparişini oluştur", type="primary", disabled=not confirm, key="hb_create_submit"):
        st.session_state["hb_create_attempted"] = True
        with st.spinner("Test envanteri doğrulanıyor ve örnek sipariş gönderiliyor..."):
            try:
                status = hb_test_create_order(order_number)
                st.session_state["hb_create_status"] = status
            except ValueError as exc:
                st.session_state["hb_create_error"] = str(exc)
            except Exception:
                st.session_state["hb_create_error"] = "Test siparişi sonucu doğrulanamadı. Tekrar göndermeden test listesini kontrol et."
        st.rerun()


# Hepsiburada test paketleme: yalnız sabit SIT servisleri.
HB_TEST_PACKAGE_BASE = "https://oms-external-sit.hepsiburada.com"
HB_TEST_PACKAGE_PATH = "/packages/merchantid/"


def hb_test_order_key(value):
    # API, 9 haneli test siparişini başına 0 ekleyerek döndürebilir.
    s = str(value).strip() if value is not None else ""
    return (s.lstrip("0") or "0") if re.fullmatch(r"[0-9]{1,20}", s) else None


def hb_test_package_api(kind, line_id=None):
    merchant_id, secret_key, user_agent = hb_test_config()
    if kind in ("peers", "pack"):
        try:
            line_id = str(uuid.UUID(str(line_id)))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Geçerli test satır ID bilgisi yok.") from None
    method, body = "GET", None
    if kind == "peers":
        path = "/lineitems/merchantid/" + merchant_id + "/packageablewith/lineitemid/" + line_id
    elif kind == "pack":
        path = HB_TEST_PACKAGE_PATH + merchant_id
        method = "POST"
        body = json.dumps({"lineItemRequests": [{"id": line_id, "quantity": 1}]}).encode("utf-8")
    elif kind == "packages":
        path = HB_TEST_PACKAGE_PATH + merchant_id + "?" + urlencode({"limit": 10, "offset": 0})
    else:
        raise ValueError("Yetkisiz test işlemi.")
    token = base64.b64encode((merchant_id + ":" + secret_key).encode("utf-8")).decode("ascii")
    req = Request(HB_TEST_PACKAGE_BASE + path, method=method, data=body, headers={
        "Authorization": "Basic " + token, "User-Agent": user_agent,
        "Accept": "application/json", "Content-Type": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            status = int(response.status)
            if not 200 <= status < 300:
                raise ValueError(f"Test servisi HTTP {status} döndürdü.")
            if kind == "pack":
                # Başarı paket listesi üzerinden ayrı doğrulanır; ham yanıt gösterilmez.
                return status, None
            raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError("Test yanıtı izin verilen boyutu aştı.")
            return status, json.loads(raw) if raw else ([] if status == 204 else None)
    except HTTPError as exc:
        if kind == "peers" and exc.code == 404:
            # Resmi dokümana göre birlikte paketlenebilecek başka kalem yok.
            return 404, []
        raise ValueError(f"Test paketleme servisi HTTP {int(exc.code)} döndürdü. Paket durumunu kontrol et.") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("Test isteğinin sonucu doğrulanamadı. Yazma isteğini yeniden göndermeden paket listesini kontrol et.") from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("Test okuma servisi beklenen JSON yanıtını vermedi.") from None


def hb_test_package_list(payload, keys):
    if isinstance(payload, list) and all(isinstance(r, dict) for r in payload):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = hb_test_field(payload, key)
            if isinstance(value, list) and all(isinstance(r, dict) for r in value):
                return value
            if isinstance(value, dict):
                for k in keys:
                    inner = hb_test_field(value, k)
                    if isinstance(inner, list) and all(isinstance(r, dict) for r in inner):
                        return inner
    raise ValueError("Test paket yanıtı liste olarak doğrulanamadı.")


def hb_test_pack_open_line(order_number):
    target = hb_test_order_key(order_number)
    if not target or target == "0":
        raise ValueError("Geçerli test sipariş numarasını gir.")
    items, _ = hb_test_extract(hb_test_get("orders", 0, 50), "orders")
    candidates = [r for r in hb_test_order_rows(items) if hb_test_order_key(r.get("Sipariş no")) == target]
    if len(candidates) != 1:
        raise ValueError("İlk 50 açık test kaydında tek bir eşleşen sipariş bulunamadı. Paketleme yapılmadı.")
    row = candidates[0]
    if (row.get("HB SKU") != HB_TEST_SAMPLE_SKU or str(row.get("Adet")) != "1"
            or str(row.get("Durum") or "").lower() != "open"):
        raise ValueError("Yalnızca doğrulanmış tek adetlik açık örnek test siparişi paketlenebilir.")
    try:
        line_id = str(uuid.UUID(str(row.get("Satır ID"))))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Test sipariş satır kimliği geçersiz.") from None
    # Listeleme servisi satıcıya özgüdür. Varsa paketleme yetkisi işaretini kontrol et.
    merchant_id, _, _ = hb_test_config()
    for item in items:
        inner = hb_test_field(item, "items", "orderItems", "lines")
        for raw in inner if isinstance(inner, list) and inner else [item]:
            if str(hb_test_scalar(raw, "id", "lineItemId", "orderLineItemId")).lower() == line_id.lower():
                if hb_test_field(raw, "canCreatePackage") is False:
                    raise ValueError("API bu test kaleminin paketlenemeyeceğini bildirdi.")
                reported_merchant = hb_test_scalar(raw, "merchantId")
                if reported_merchant and str(reported_merchant).lower() != merchant_id.lower():
                    raise ValueError("Test satıcısı eşleşmedi. Paketleme yapılmadı.")
    _, peer_payload = hb_test_package_api("peers", line_id)
    peers = hb_test_package_list(peer_payload, ("lineItems", "items", "data", "result", "content"))
    if peers:
        raise ValueError("Bu test siparişinde başka paketlenebilir kalemler var. Güvenlik için toplu paketleme yapılmadı.")
    return {"order": str(row["Sipariş no"]), "line_id": line_id, "sku": row["HB SKU"], "quantity": 1}


def hb_test_package_verify(order_number, line_id):
    _, payload = hb_test_package_api("packages")
    packages = hb_test_package_list(payload, ("packages", "items", "content", "data", "result"))
    hits = []
    for pack in packages:
        lines = hb_test_field(pack, "items", "lineItems")
        if not isinstance(lines, list):
            continue
        for line in lines:
            if isinstance(line, dict) and str(hb_test_scalar(line, "lineItemId", "id")).lower() == line_id.lower():
                line_order = hb_test_scalar(line, "orderNumber", "orderNo")
                if line_order is not None and hb_test_order_key(line_order) != hb_test_order_key(order_number):
                    continue
                hits.append({
                    "Sipariş no": line_order or order_number,
                    "Paket no": hb_test_scalar(pack, "packageNumber"),
                    "Kargo barkodu": hb_test_scalar(pack, "barcode"),
                    "Durum": hb_test_scalar(pack, "status"),
                    "Adet": hb_test_scalar(line, "quantity"),
                })
    return hits


def hb_test_package_panel():
    st.subheader("Test siparişini paketle")
    st.info("Yalnızca SIT hesabındaki tek adetlik örnek sipariş paketlenir. Gerçek kargo, fatura ve merkez stok değişmez.")
    attempted = st.session_state.get("hb_pack_attempt")
    if attempted:
        st.write("Test sipariş no: " + attempted["order"])
        if st.session_state.get("hb_pack_status"):
            st.success(f"Test paketleme isteği HTTP {st.session_state['hb_pack_status']} ile kabul edildi.")
        if st.session_state.get("hb_pack_error"):
            st.warning(st.session_state["hb_pack_error"])
        if st.button("Test paketini listeden doğrula", key="hb_pack_verify"):
            try:
                hits = hb_test_package_verify(attempted["order"], attempted["line_id"])
                if hits:
                    st.success("Test paketi Hepsiburada API listesinden doğrulandı.")
                    st.dataframe(pd.DataFrame(hits), hide_index=True, use_container_width=True)
                else:
                    st.warning("İlk 10 test paketinde henüz bulunamadı. Yeniden paketleme yapmadan daha sonra doğrula.")
            except ValueError as exc:
                st.error(str(exc))
            except Exception:
                st.error("Test paket listesi doğrulanamadı.")
        st.caption("Bu oturumda aynı paketleme isteği yeniden gönderilmez.")
        return
    order_number = st.text_input("Test sipariş numarası", value=str(st.session_state.get("hb_create_number", "")),
                                 key="hb_pack_number", placeholder="Test sipariş numarası")
    if st.button("Test siparişini kontrol et", key="hb_pack_check"):
        st.session_state.pop("hb_pack_preview", None)
        try:
            preview = hb_test_pack_open_line(order_number)
            st.session_state["hb_pack_preview"] = preview
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Test siparişi kontrol edilemedi.")
    preview = st.session_state.get("hb_pack_preview")
    if not preview or hb_test_order_key(preview["order"]) != hb_test_order_key(order_number):
        return
    st.success("Açık test siparişi ve paketlenebilir kalem doğrulandı.")
    st.write("Sipariş: " + preview["order"] + " · " + preview["sku"] + " · Adet: 1")
    confirm = st.checkbox("Sadece bu test siparişini, 1 adet olarak paketlemeyi onaylıyorum.", key="hb_pack_confirm")
    if st.button("Test paketini oluştur", type="primary", disabled=not confirm, key="hb_pack_submit"):
        try:
            current = hb_test_pack_open_line(order_number)
            if current != preview:
                raise ValueError("Test siparişi değişmiş. Önce yeniden kontrol et.")
        except ValueError as exc:
            st.error(str(exc))
            return
        except Exception:
            st.error("Test siparişi tekrar doğrulanamadı. Paketleme gönderilmedi.")
            return
        st.session_state["hb_pack_attempt"] = current
        with st.spinner("Yalnızca SIT test paketi oluşturuluyor..."):
            try:
                status, _ = hb_test_package_api("pack", current["line_id"])
                st.session_state["hb_pack_status"] = status
            except ValueError as exc:
                st.session_state["hb_pack_error"] = str(exc)
            except Exception:
                st.session_state["hb_pack_error"] = "Test paketleme sonucu belirsiz. Tekrar göndermeden paket listesini kontrol et."
        st.rerun()


# Yalnız Hepsiburada SIT envanteri: tek örnek ürün, iki alan, açık onay.
# https://developers.hepsiburada.com/tr/companies/hepsiburada?category=listeleme&product=listeleme&version=v1&op=uploadInventory&view=endpoint
HB_TEST_INVENTORY_MERCHANT_SKU = "8660802687527"


def hb_test_inventory_number(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("Test envanterinde stok veya fiyat bilgisi eksik.")
    try:
        n = Decimal(str(value).replace(",", "."))
    except (InvalidOperation, ValueError):
        raise ValueError("Test envanterinde sayısal veri tanınamadı.") from None
    if not n.is_finite() or n < 0 or n > Decimal("100000000"):
        raise ValueError("Test envanterinde beklenmeyen stok veya fiyat değeri var.")
    return n


def hb_test_inventory_current():
    items, _ = hb_test_extract(hb_test_get("listings", 0, 50), "listings")
    candidates = [r for r in hb_test_listing_rows(items)
                  if r["HB SKU"] == HB_TEST_SAMPLE_SKU]
    if len(candidates) != 1 or str(candidates[0]["Satıcı SKU"]) != HB_TEST_INVENTORY_MERCHANT_SKU:
        raise ValueError("Beklenen tek örnek ürün ve satıcı SKU eşleşmedi. Hiçbir güncelleme gönderilmedi.")
    row = candidates[0]
    stock = hb_test_inventory_number(row["Test stoku"])
    price = hb_test_inventory_number(row["Test fiyatı (TL)"])
    if stock != stock.to_integral_value() or price != price.quantize(Decimal("0.01")):
        raise ValueError("Test stoğu veya fiyatı geçerli hassasiyette değil.")
    return {"stock": int(stock), "price": str(price.quantize(Decimal("0.01"))),
            "name": str(row.get("Ürün adı") or HB_TEST_SAMPLE_SKU)}


def hb_test_inventory_target(current):
    old_stock, old_price = current["stock"], Decimal(current["price"])
    # Küçük bir değişiklik: stok bir adet artar, fiyat yaklaşık %1.
    target_price = (old_price * Decimal("1.01")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if old_price == 0:
        target_price = Decimal("100.00")
    elif target_price == old_price:
        target_price += Decimal("0.01")
    return {"stock": old_stock + 1, "price": str(target_price)}


def hb_test_inventory_api(kind, target=None, upload_id=None):
    merchant_id, secret_key, user_agent = hb_test_config()
    url = HB_TEST_ENDPOINTS["listings"] + merchant_id + "/inventory-uploads"
    method, body = "GET", None
    if kind == "send":
        if not isinstance(target, dict) or type(target.get("stock")) is not int:
            raise ValueError("Geçersiz test stok hedefi.")
        stock = target["stock"]
        price = hb_test_inventory_number(target.get("price"))
        if not 1 <= stock <= 100000001 or not 0 < price <= Decimal("100000000") or price != price.quantize(Decimal("0.01")):
            raise ValueError("Geçersiz test stok veya fiyat hedefi.")
        method = "POST"
        # Listing alan adları: SKU'lar ve yalnız stok/fiyat; başka ayar gönderilmez.
        body = json.dumps([{"HepsiburadaSku": HB_TEST_SAMPLE_SKU,
                            "MerchantSku": HB_TEST_INVENTORY_MERCHANT_SKU,
                            "AvailableStock": stock, "Price": float(price)}]).encode("utf-8")
    elif kind == "status":
        try:
            upload_id = str(uuid.UUID(str(upload_id)))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Geçerli Inventory Upload ID bulunamadı.") from None
        url += "/id/" + upload_id
    else:
        raise ValueError("Yetkisiz test işlemi.")
    token = base64.b64encode((merchant_id + ":" + secret_key).encode("utf-8")).decode("ascii")
    req = Request(url, method=method, data=body, headers={
        "Authorization": "Basic " + token, "User-Agent": user_agent,
        "Accept": "application/json", "Content-Type": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            status = int(response.status)
            if not 200 <= status < 300:
                raise ValueError(f"Test servisi HTTP {status} döndürdü.")
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("Test yanıtı izin verilen boyutu aştı.")
            return status, json.loads(raw) if raw else None
    except HTTPError as exc:
        raise ValueError(f"Test envanter servisi HTTP {int(exc.code)} döndürdü. Sonucu kontrol etmeden tekrar gönderme.") from None
    except (URLError, TimeoutError, OSError, json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("Test isteğinin sonucu doğrulanamadı. Tekrar göndermeden mevcut envanteri kontrol et.") from None


def hb_test_inventory_upload_id(payload):
    candidate = payload if isinstance(payload, str) else hb_test_scalar(payload, "id", "inventoryUploadId")
    try:
        return str(uuid.UUID(str(candidate)))
    except (ValueError, TypeError, AttributeError):
        return None


def hb_test_inventory_result(payload, upload_id):
    if not isinstance(payload, dict) or hb_test_inventory_upload_id(payload) != upload_id:
        raise ValueError("Güncelleme takip kimliği API sonucuyla eşleşmedi.")
    status = str(hb_test_scalar(payload, "status") or "").strip()
    all_fields = {str(k).casefold(): v for k, v in payload.items()}
    errors = all_fields.get("errors")
    validations = all_fields.get("pricevalidations")
    # Ham hata yanıtını (ve olası özel bilgileri) ekrana yazma.
    has_issue = bool(errors) or bool(validations)
    total = hb_test_scalar(payload, "total")
    done = status.casefold() == "done" and not has_issue and str(total) == "1"
    safe_status = status if re.fullmatch(r"[A-Za-z ]{1,40}", status) else "Belirsiz"
    return {"status": safe_status, "done": done, "issue": has_issue, "total": total if isinstance(total, int) and not isinstance(total, bool) else None}


def hb_test_inventory_panel():
    st.subheader("Test stok ve fiyat güncelle")
    st.info("Sadece Hepsiburada SIT test hesabındaki tek örnek ürün değiştirilir. Merkez depo ve gerçek mağaza etkilenmez.")
    attempt = st.session_state.get("hb_inventory_attempt")
    if not attempt:
        if st.button("Test ürününü kontrol et", key="hb_inventory_check"):
            st.session_state.pop("hb_inventory_preview", None)
            try:
                current = hb_test_inventory_current()
                st.session_state["hb_inventory_preview"] = {"current": current, "target": hb_test_inventory_target(current)}
            except ValueError as exc:
                st.error(str(exc))
            except Exception:
                st.error("Test ürünü okunamadı. Güncelleme yapılmadı.")
        preview = st.session_state.get("hb_inventory_preview")
        if not preview:
            return
        st.write("**" + preview["current"]["name"] + "**")
        st.caption("HB SKU: " + HB_TEST_SAMPLE_SKU + " · Satıcı SKU: " + HB_TEST_INVENTORY_MERCHANT_SKU)
        st.dataframe(pd.DataFrame([
            {"": "Mevcut", "Stok": preview["current"]["stock"], "Fiyat (TL)": preview["current"]["price"]},
            {"": "Test hedefi", "Stok": preview["target"]["stock"], "Fiyat (TL)": preview["target"]["price"]},
        ]), hide_index=True, use_container_width=True)
        confirm = st.checkbox("Yalnızca bu test ürününün gösterilen stok ve fiyatını güncellemeyi onaylıyorum.", key="hb_inventory_confirm")
        if st.button("Test stok ve fiyatını gönder", type="primary", disabled=not confirm, key="hb_inventory_send"):
            try:
                if hb_test_inventory_current() != preview["current"]:
                    st.session_state.pop("hb_inventory_preview", None)
                    raise ValueError("Test ürünü değişmiş. Önce yeniden kontrol et.")
            except ValueError as exc:
                st.error(str(exc))
                return
            except Exception:
                st.error("Test ürünü yeniden doğrulanamadı. Güncelleme gönderilmedi.")
                return
            st.session_state["hb_inventory_attempt"] = preview
            try:
                status, payload = hb_test_inventory_api("send", target=preview["target"])
                st.session_state["hb_inventory_http"] = status
                st.session_state["hb_inventory_upload_id"] = hb_test_inventory_upload_id(payload)
            except ValueError as exc:
                st.session_state["hb_inventory_error"] = str(exc)
            except Exception:
                st.session_state["hb_inventory_error"] = "Test isteğinin sonucu belirsiz. Yeniden göndermeden kontrol et."
            st.rerun()
        return
    target = attempt["target"]
    st.write(f"Test hedefi: {target['stock']} adet · {target['price']} TL")
    status = st.session_state.get("hb_inventory_http")
    upload_id = st.session_state.get("hb_inventory_upload_id")
    if status:
        st.success(f"Test envanter isteği HTTP {status} ile kabul edildi.")
    if upload_id:
        st.write("Inventory Upload ID")
        st.code(upload_id)
    elif status:
        st.warning("Takip kimliği alınamadı; listeyi kontrol et. Güncellemeyi yeniden gönderme.")
    if st.session_state.get("hb_inventory_error"):
        st.warning(st.session_state["hb_inventory_error"])
    if st.button("Test stok ve fiyatını doğrula", type="primary", key="hb_inventory_verify"):
        status_result = None
        if upload_id:
            try:
                _, payload = hb_test_inventory_api("status", upload_id=upload_id)
                status_result = hb_test_inventory_result(payload, upload_id)
                st.write("İşlem durumu: " + status_result["status"])
                if status_result["issue"]:
                    st.warning("API işlemde hata veya fiyat doğrulama uyarısı bildirdi. Yeniden gönderme.")
            except ValueError as exc:
                st.warning(str(exc))
            except Exception:
                st.warning("İşlem takip sonucu okunamadı.")
        try:
            current = hb_test_inventory_current()
            st.dataframe(pd.DataFrame([{"HB SKU": HB_TEST_SAMPLE_SKU,
                                        "Test stoku": current["stock"], "Test fiyatı (TL)": current["price"]}]),
                         hide_index=True, use_container_width=True)
            matched = current["stock"] == target["stock"] and current["price"] == target["price"]
            if matched and status_result and status_result["done"]:
                st.success("Test stok ve fiyat güncellemesi tamamlandı; her iki değer API listesinden doğrulandı.")
            elif matched:
                st.info("Stok ve fiyat hedefle eşleşiyor. İşlem takip sonucu henüz kesin doğrulanmadı.")
            else:
                st.warning("Test değerleri henüz hedefle eşleşmedi. Biraz sonra yeniden doğrula; yeni istek gönderme.")
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Test envanteri listeden doğrulanamadı.")
    st.caption("Bu oturumda yalnız bir güncelleme isteği gönderilir. Oturumu yenileyip yeniden göndermeden önce test panelini kontrol et.")


# Katalog SIT: resmi dokümandaki örnek kategori ve görsel kullanılır.
# Hiçbir merkez ürün veya gerçek fiyat/stok gönderilmez.
HB_TEST_CATALOG_BASE = "https://mpop-sit.hepsiburada.com/product/api/"
HB_TEST_CATALOG_CATEGORY = 18021982
HB_TEST_CATALOG_IMAGE = "https://productimages.hepsiburada.net/s/27/552/10194862145586.jpg"


def hb_test_catalog_id(value):
    s = str(value or "").strip()
    return s if re.fullmatch(r"[A-Za-z0-9_-]{6,128}", s) else None


def hb_test_catalog_api(kind, category=None, attribute=None, tracking_id=None, product=None):
    merchant, secret, agent = hb_test_config()
    method, body, content_type = "GET", None, "application/json"
    if kind in ("attributes", "values"):
        if type(category) is not int or category <= 0:
            raise ValueError("Test kategori ID geçersiz.")
        path = "categories/" + str(category)
        if kind == "attributes":
            path += "/attributes?version=2"
        else:
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,150}", str(attribute or "")):
                raise ValueError("Test özellik ID geçersiz.")
            path += "/attribute/" + str(attribute) + "/values?version=5&page=0&size=100"
    elif kind == "categories":
        path = "categories/get-all-categories?leaf=true&status=ACTIVE&available=true&version=1&page=0&size=2000"
    elif kind == "status":
        track = hb_test_catalog_id(tracking_id)
        if not track:
            raise ValueError("Geçerli Tracking ID yok.")
        path = "products/status/" + track + "?version=1&page=0&size=10"
    elif kind == "send":
        if not isinstance(product, dict) or product.get("merchant") != merchant or product.get("categoryId") != HB_TEST_CATALOG_CATEGORY:
            raise ValueError("Test satıcı/kategori doğrulaması başarısız.")
        attrs = product.get("attributes")
        if (not isinstance(attrs, dict) or not re.fullmatch(r"KOZA-SIT-[A-F0-9]{12}", str(attrs.get("merchantSku", "")))
                or attrs.get("stock") != "0" or attrs.get("price") != "0"
                or not re.fullmatch(r"20[0-9]{11}", str(attrs.get("Barcode", "")))):
            raise ValueError("Sadece sıfır stoklu örnek katalog ürünü gönderilebilir.")
        # Resmi API .json dosyasını form-data içindeki file alanında bekler.
        boundary = "KozaTest" + uuid.uuid4().hex
        raw_json = json.dumps([product], ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(raw_json) > 128 * 1024:
            raise ValueError("Test ürün dosyası çok büyük.")
        body = (("--" + boundary + "\r\n"
                 'Content-Disposition: form-data; name="file"; filename="koza-sit.json"\r\n'
                 "Content-Type: application/json\r\n\r\n").encode("ascii")
                + raw_json + ("\r\n--" + boundary + "--\r\n").encode("ascii"))
        content_type = "multipart/form-data; boundary=" + boundary
        method, path = "POST", "products/import?version=1"
    else:
        raise ValueError("Yetkisiz test katalog işlemi.")
    token = base64.b64encode((merchant + ":" + secret).encode("utf-8")).decode("ascii")
    req = Request(HB_TEST_CATALOG_BASE + path, method=method, data=body, headers={
        "Authorization": "Basic " + token, "User-Agent": agent,
        "Accept": "application/json", "Content-Type": content_type,
    })
    try:
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            http = int(response.status)
            if not 200 <= http < 300:
                raise ValueError(f"Test katalog servisi HTTP {http} döndürdü.")
            raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError("Test katalog yanıtı çok büyük.")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Test katalog yanıtı beklenen biçimde değil.")
            code = hb_test_scalar(payload, "code")
            if hb_test_field(payload, "success") is False or (code is not None and str(code) != "0"):
                code_text = str(code) if re.fullmatch(r"[0-9]{1,10}", str(code)) else "belirtilmedi"
                raise ValueError("Test katalog işlemi reddedildi. API kodu: " + code_text)
            return http, payload
    except HTTPError as exc:
        code = int(exc.code)
        raise ValueError(f"Test katalog servisi HTTP {code} döndürdü. Yazma isteğini yeniden göndermeden durumu kontrol et.") from None
    except (URLError, TimeoutError, OSError, json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("Test katalog isteğinin sonucu doğrulanamadı. Tekrar göndermeden kontrol et.") from None


def hb_test_catalog_attribute_rows(payload):
    data = hb_test_field(payload, "data")
    if not isinstance(data, (dict, list)):
        raise ValueError("Test kategori özellik verisi bulunamadı.")
    records = {}
    def visit(node, depth=0):
        if depth > 8:
            return
        if isinstance(node, dict):
            aid = hb_test_scalar(node, "id", "attributeId")
            mandatory = hb_test_field(node, "mandatory", "required")
            if (isinstance(aid, (str, int)) and not isinstance(aid, bool)
                    and re.fullmatch(r"[A-Za-z0-9_.-]{1,150}", str(aid))
                    and (isinstance(mandatory, bool) or str(mandatory).lower() in ("true", "false"))):
                records[str(aid)] = {"id": str(aid),
                                    "name": str(hb_test_scalar(node, "name") or aid),
                                    "mandatory": mandatory is True or str(mandatory).lower() == "true",
                                    "type": str(hb_test_scalar(node, "type") or "").casefold()}
            for v in node.values():
                if isinstance(v, (dict, list)):
                    visit(v, depth+1)
        elif isinstance(node, list):
            for v in node:
                visit(v, depth+1)
    visit(data)
    if not records:
        raise ValueError("Kategori özellikleri tanınamadı. Ürün gönderilmedi.")
    return list(records.values())


def hb_test_catalog_enum_values(category, attribute):
    _, payload = hb_test_catalog_api("values", category=category, attribute=attribute)
    data = hb_test_field(payload, "data")
    if isinstance(data, dict):
        data = hb_test_field(data, "values", "content", "items", "data")
    if not isinstance(data, list):
        return []
    return [str(v) for row in data if isinstance(row, dict)
            for v in [hb_test_scalar(row, "value")] if isinstance(v, (str, int)) and str(v).strip()]


def hb_test_catalog_prepare():
    merchant, _, _ = hb_test_config()
    category = HB_TEST_CATALOG_CATEGORY
    # Güncel kategori özelliği kontrolü: yalnız leaf ve available kategorileri kabul eden API.
    _, schema = hb_test_catalog_api("attributes", category=category)
    records = hb_test_catalog_attribute_rows(schema)
    suffix = uuid.uuid4().hex[:12].upper()
    sku = "KOZA-SIT-" + suffix
    # SIT ortamına özgü, 20 ile başlayan iç kullanım test barkodu (EAN-13 kontrol hanesi).
    prefix = "20" + str(int(suffix, 16) % 10**10).zfill(10)
    check = (10 - sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(prefix)) % 10) % 10
    attrs = {
        "merchantSku": sku, "VaryantGroupID": sku, "Barcode": prefix + str(check),
        "UrunAdi": "TEST Katalog Örnek Ürün",
        "UrunAciklamasi": "Yalnızca SIT teknik entegrasyon testi için oluşturulmuş örnek ürün. Gerçek satışa yönelik değildir.",
        "Marka": "Nike", "GarantiSuresi": 24, "kg": "1", "tax_vat_rate": "20",
        "price": "0", "stock": "0", "Image1": HB_TEST_CATALOG_IMAGE,
        "renk_variant_property": "Siyah", "ebatlar_variant_property": "Büyük Ebat",
    }
    lookup = {k.casefold(): k for k in attrs}
    required = [r for r in records if r["mandatory"]]
    if len(required) > 40:
        raise ValueError("Test kategori çok sayıda zorunlu alan içeriyor. Gönderilmedi.")
    for r in required:
        aid = r["id"]
        known = lookup.get(aid.casefold())
        if known:
            # Temel alanlar örnek şemadaki doğru anahtar adlarıyla tutulur.
            if r["type"] == "enum" and known in ("Marka", "renk_variant_property", "ebatlar_variant_property", "tax_vat_rate"):
                values = hb_test_catalog_enum_values(category, aid)
                if values and str(attrs[known]) not in values:
                    attrs[known] = values[0]
            continue
        if r["type"] == "enum":
            values = hb_test_catalog_enum_values(category, aid)
            if not values:
                raise ValueError("Zorunlu test özellik değeri okunamadı: " + aid)
            attrs[aid] = values[0]
        elif r["type"] in ("integer", "number", "decimal", "double", "long"):
            attrs[aid] = "1"
        else:
            attrs[aid] = "TEST"
    # Ek görseller zorunlu ise resmi örnek görsel; test stoğu/fiyatı hiçbir zaman artmaz.
    for key in list(attrs):
        if re.fullmatch(r"image[1-9][0-9]?", key, re.IGNORECASE) and key != "Image1":
            attrs[key] = HB_TEST_CATALOG_IMAGE
    return {"product": {"categoryId": category, "merchant": merchant, "attributes": attrs},
            "required": [{"Özellik": r["name"], "ID": r["id"]} for r in required]}


def hb_test_catalog_tracking(payload):
    direct = hb_test_catalog_id(hb_test_scalar(payload, "trackingId"))
    if direct:
        return direct
    data = hb_test_field(payload, "data")
    if isinstance(data, str):
        return hb_test_catalog_id(data)
    if isinstance(data, dict):
        return hb_test_catalog_id(hb_test_scalar(data, "trackingId"))
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
        return hb_test_catalog_id(hb_test_scalar(data[0], "trackingId"))
    return None


def hb_test_catalog_result(payload, sku):
    data = hb_test_field(payload, "data")
    if isinstance(data, dict):
        data = hb_test_field(data, "items", "content", "products", "data")
    if not isinstance(data, list):
        raise ValueError("Katalog durum yanıtı beklenen ürün listesi biçiminde değil.")
    hits = [row for row in data if isinstance(row, dict)
            and str(hb_test_scalar(row, "merchantSku")) == sku]
    if len(hits) != 1:
        return None
    row = hits[0]
    merchant, _, _ = hb_test_config()
    reported = hb_test_scalar(row, "merchant", "merchantId")
    if reported and str(reported).lower() != merchant.lower():
        raise ValueError("Test satıcısı eşleşmedi.")
    status = str(hb_test_scalar(row, "importStatus") or "Belirsiz")
    product_status = str(hb_test_scalar(row, "productStatus") or "Belirsiz")
    validations = hb_test_field(row, "validationResults") or []
    messages = hb_test_field(row, "importMessages") or []
    has_error = bool(validations) or (bool(messages) and not isinstance(messages, list))
    if isinstance(messages, list):
        has_error = has_error or any(str(hb_test_scalar(m, "severity") or "").upper() == "ERROR" for m in messages)
    fields = []
    if isinstance(validations, list):
        for item in validations[:20]:
            name = hb_test_scalar(item, "attributeName")
            if name and re.fullmatch(r"[A-Za-z0-9_. ÇĞİÖŞÜçğıöşü-]{1,100}", str(name)):
                fields.append(str(name))
    return {"import_status": status if re.fullmatch(r"[A-Za-z_ -]{1,50}", status) else "Belirsiz",
            "product_status": product_status if len(product_status) <= 60 else "Belirsiz",
            "success": status.upper() == "SUCCESS" and not has_error, "error": has_error, "fields": fields}


def hb_test_catalog_panel():
    st.subheader("Test katalog ürünü gönder")
    st.info("Sadece SIT test kataloğuna örnek ürün gönderilir. Merkez depo, canlı mağaza ve gerçek ürünler değişmez. Stok ve fiyat sıfırdır.")
    attempt = st.session_state.get("hb_catalog_attempt")
    if not attempt:
        if st.button("Örnek katalog ürününü hazırla", key="hb_catalog_prepare"):
            st.session_state.pop("hb_catalog_preview", None)
            with st.spinner("Test kategori özellikleri kontrol ediliyor..."):
                try:
                    st.session_state["hb_catalog_preview"] = hb_test_catalog_prepare()
                except ValueError as exc:
                    st.error(str(exc))
                except Exception:
                    st.error("Test katalog örneği hazırlanamadı. Hiçbir ürün gönderilmedi.")
        preview = st.session_state.get("hb_catalog_preview")
        if not preview:
            return
        product = preview["product"]
        attrs = product["attributes"]
        st.success("Test kategori özellikleri okunarak örnek ürün hazırlandı.")
        st.write("Ürün: " + attrs["UrunAdi"])
        st.write("Test SKU: " + attrs["merchantSku"] + " · Test barkodu: " + attrs["Barcode"])
        st.write("Kategori ID: " + str(product["categoryId"]) + " · Stok: 0 · Fiyat: 0 TL")
        with st.expander("Zorunlu test özellikleri"):
            st.dataframe(pd.DataFrame(preview["required"]), hide_index=True, use_container_width=True)
        confirm = st.checkbox("Sadece bu örnek ürünü sıfır stok ve fiyatla SIT test kataloğuna göndermeyi onaylıyorum.", key="hb_catalog_confirm")
        if st.button("Test katalog ürününü gönder", type="primary", disabled=not confirm, key="hb_catalog_send"):
            st.session_state["hb_catalog_attempt"] = {"sku": attrs["merchantSku"]}
            try:
                http, payload = hb_test_catalog_api("send", product=product)
                st.session_state["hb_catalog_http"] = http
                st.session_state["hb_catalog_tracking"] = hb_test_catalog_tracking(payload)
            except ValueError as exc:
                st.session_state["hb_catalog_error"] = str(exc)
            except Exception:
                st.session_state["hb_catalog_error"] = "Test gönderimi sonucu belirsiz. Yeniden göndermeden kontrol et."
            st.rerun()
        return
    st.write("Test SKU: " + attempt["sku"])
    tracking = st.session_state.get("hb_catalog_tracking")
    http = st.session_state.get("hb_catalog_http")
    if http and tracking:
        st.success(f"Test katalog gönderimi HTTP {http} ile kabul edildi. Tracking ID alındı.")
        st.code(tracking)
    elif http:
        st.warning(f"Test servisinden HTTP {http} geldi ancak Tracking ID doğrulanamadı. Yeniden gönderme.")
    if st.session_state.get("hb_catalog_error"):
        st.warning(st.session_state["hb_catalog_error"])
    if tracking and st.button("Test katalog sonucunu doğrula", type="primary", key="hb_catalog_verify"):
        try:
            _, payload = hb_test_catalog_api("status", tracking_id=tracking)
            result = hb_test_catalog_result(payload, attempt["sku"])
            if result is None:
                st.info("Test ürününün işlem sonucu henüz görünmüyor. Biraz sonra yeniden doğrula; yeni istek gönderme.")
            else:
                st.write("Aktarım durumu: " + result["import_status"])
                st.write("Ürün durumu: " + result["product_status"])
                if result["success"]:
                    st.success("Test katalog aktarımı başarıyla doğrulandı. Tracking ID destek kaydında kullanılabilir.")
                elif result["error"] or result["import_status"].upper() == "FAILED":
                    st.warning("API ürün aktarımında hata bildirdi. Test henüz tamamlanmadı.")
                    if result["fields"]:
                        st.write("Kontrol edilecek özellikler: " + ", ".join(result["fields"]))
                else:
                    st.info("İşlem henüz tamamlanmadı. Tracking ID ile daha sonra yeniden kontrol et.")
        except ValueError as exc:
            st.warning(str(exc))
        except Exception:
            st.error("Katalog test sonucu okunamadı.")
    st.caption("Bu oturumda tek gönderim yapılır; yeni istek göndermeden önce mevcut Tracking ID'yi sakla.")


def hepsiburada_test_page():
    st.subheader("Hepsiburada Test Entegrasyonu")
    st.info("TEST (SIT) · Listeleme, test siparişi, paketleme, stok/fiyat ve onaylı katalog gönderimi. Canlı mağaza, fiyatlar, siparişler ve merkez stoklar değişmez.")
    try:
        hb_test_config()
        st.caption("Test bağlantı bilgileri tanımlı. API anahtarları gösterilmez.")
    except ValueError as exc:
        st.warning(str(exc))
        return

    mode = st.radio("Test işlemi", ["Test envanterini listele", "Test siparişlerini listele", "Test siparişi oluştur", "Test siparişini paketle", "Test stok ve fiyat güncelle", "Test katalog ürünü gönder"],
                    horizontal=True, key="hb_test_mode")
    if mode == "Test siparişi oluştur":
        hb_test_create_panel()
        return
    if mode == "Test siparişini paketle":
        hb_test_package_panel()
        return
    if mode == "Test stok ve fiyat güncelle":
        hb_test_inventory_panel()
        return
    if mode == "Test katalog ürünü gönder":
        hb_test_catalog_panel()
        return
    kind = "listings" if mode == "Test envanterini listele" else "orders"
    a, b = st.columns(2)
    offset = a.number_input("Atlanacak kayıt sayısı", min_value=0, max_value=100000,
                            value=0, step=20, key="hb_test_offset_" + kind)
    limit = b.selectbox("Bir sayfadaki kayıt sayısı", [10, 20, 50], index=1, key="hb_test_limit_" + kind)
    if kind == "orders":
        st.caption("Ödemesi tamamlanmış, paketlenecek test siparişleri sorgulanır. Test siparişi henüz oluşturulmadıysa liste boş gelebilir.")
    else:
        st.caption("Hepsiburada'nın test hesabına yüklediği örnek ürünler sorgulanır. Bunlar merkez depoya aktarılmaz.")
    signature = (kind, int(offset), int(limit))
    if st.button("Bağlantıyı test et ve listele", type="primary", key="hb_test_fetch_" + kind):
        # Önceki sonuçla yeni sorgunun karıştırılmasını önle.
        st.session_state.pop("hb_test_result_" + kind, None)
        with st.spinner("Hepsiburada test servisine bağlanılıyor..."):
            try:
                payload = hb_test_get(kind, int(offset), int(limit))
                items, total = hb_test_extract(payload, kind)
                records = hb_test_listing_rows(items) if kind == "listings" else hb_test_order_rows(items)
                st.session_state["hb_test_result_" + kind] = {
                    "signature": signature, "records": records, "total": total, "count": len(items),
                    "fetched_at": datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M:%S"),
                }
            except ValueError as exc:
                st.error(str(exc))
            except Exception:
                st.error("Test bağlantısının sonucu doğrulanamadı. Hiçbir kayıt değiştirilmedi.")
    saved = st.session_state.get("hb_test_result_" + kind)
    if saved and saved.get("signature") == signature:
        st.success("Hepsiburada test API bağlantısı başarılı.")
        a, b = st.columns(2)
        a.metric("Bu sayfada gelen kayıt", saved["count"])
        b.metric("API toplam kayıt bilgisi", saved["total"] if saved["total"] is not None else "Belirtilmedi")
        st.caption("Son sorgu: " + saved["fetched_at"] + " · Türkiye saati")
        if saved["records"]:
            if not any(any(value is not None for value in row.values()) for row in saved["records"]):
                st.warning("Kayıt geldi ancak alanları tanınamadı. Yanıt biçimi kontrol edilmeli.")
            else:
                st.dataframe(pd.DataFrame(saved["records"]), hide_index=True, use_container_width=True)
        else:
            st.info("Bu sayfada test kaydı bulunamadı.")
    st.divider()
    st.caption("Bu test ekranındaki tüm işlemler yalnız SIT ortamında çalışır; gerçek mağaza değiştirilmez.")


# Live Hepsiburada: only two explicitly allowlisted GET endpoints.
# Separate credentials and state from SIT; no write endpoint or automatic stock operation.
HB_LIVE_ENDPOINTS = {
    "listings": "https://listing-external.hepsiburada.com/listings/merchantid/",
    "orders": "https://oms-external.hepsiburada.com/orders/merchantid/",
}


def hb_live_config():
    try:
        merchant = str(st.secrets["HEPSIBURADA_LIVE_MERCHANT_ID"]).strip()
        secret = str(st.secrets["HEPSIBURADA_LIVE_SECRET_KEY"]).strip()
        agent = str(st.secrets["HEPSIBURADA_LIVE_USER_AGENT"]).strip()
        test_id = str(st.secrets.get("HEPSIBURADA_TEST_MERCHANT_ID") or "").strip()
        test_key = str(st.secrets.get("HEPSIBURADA_TEST_SECRET_KEY") or "").strip()
    except Exception:
        raise ValueError("Streamlit Secrets bölümünde üç HEPSIBURADA_LIVE bilgisi tanımlı olmalı.") from None
    try:
        merchant = str(uuid.UUID(merchant))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Canlı Mağaza ID geçerli bir UUID değil. Secrets bölümünü kontrol et.") from None
    if not secret or len(secret)>1024 or any(c in secret for c in "\r\n") or secret.upper() in ("SERVİS ANAHTARI", "SERVIS ANAHTARI", "SECRET_KEY", "BURAYA_SECRET_KEY"):
        raise ValueError("Canlı servis anahtarı eksik veya geçersiz.")
    if agent != "kozadukkan_dev":
        raise ValueError("Canlı User-Agent kozadukkan_dev olmalıdır.")
    if (test_id and merchant.casefold()==test_id.casefold()) or (test_key and secret==test_key):
        raise ValueError("Test ve canlı bağlantı bilgileri aynı olamaz. Canlı mağaza bilgilerini kontrol et.")
    return merchant, secret, agent


def hb_live_get(kind, offset=0, limit=20):
    if kind not in HB_LIVE_ENDPOINTS:
        raise ValueError("Bu canlı sorguya izin verilmiyor.")
    if type(offset) is not int or not 0<=offset<=100000 or type(limit) is not int or not 1<=limit<=50:
        raise ValueError("Geçersiz sayfalama.")
    merchant, secret, agent = hb_live_config()
    auth = base64.b64encode((merchant+":"+secret).encode("utf-8")).decode("ascii")
    url=HB_LIVE_ENDPOINTS[kind]+merchant+"?"+urlencode({"offset":offset,"limit":limit})
    req=Request(url, method="GET", headers={"Authorization":"Basic "+auth,
                "User-Agent":agent,"Accept":"application/json","Content-Type":"application/json"})
    try:
        with build_opener(NoRedirect()).open(req,timeout=25) as response:
            if response.status!=200:
                raise ValueError("Canlı API beklenen HTTP 200 yanıtını vermedi.")
            raw=response.read(8*1024*1024+1)
        if len(raw)>8*1024*1024:
            raise ValueError("Yanıt çok büyük; sayfa boyutunu küçült.")
        return json.loads(raw)
    except HTTPError as exc:
        status=int(exc.code)
        exc.close()
        message={
            400:"Sorgu kabul edilmedi. Sayfalama ayarlarını kontrol et.",
            401:"Canlı Mağaza ID veya servis anahtarı kabul edilmedi. Yetki durumunu ve Secrets bilgilerini kontrol et.",
            403:"Canlı API erişim yetkisi henüz doğrulanmadı. Entegratör Beklemede ise Aktif olduktan sonra yeniden dene.",
            404:"Canlı mağaza veya servis bulunamadı.",
            429:"İstek limiti aşıldı. Biraz bekle.",
        }.get(status,"Canlı servis isteği tamamlanamadı.")
        raise ValueError(f"HTTP {status}: {message}") from None
    except (URLError,TimeoutError,OSError):
        raise ValueError("Hepsiburada canlı servisine ulaşılamadı.") from None
    except (json.JSONDecodeError,UnicodeDecodeError):
        raise ValueError("Canlı API geçerli JSON yanıtı döndürmedi.") from None


def hb_live_extract(payload, kind):
    if isinstance(payload,dict):
        lowered={str(k).casefold():v for k,v in payload.items()}
        if (lowered.get("error") not in (None,"",False,[],{}) or
            lowered.get("errors") not in (None,"",False,[],{}) or
            lowered.get("success") is False or lowered.get("issuccess") is False):
            raise ValueError("Canlı API hata bildirdi; kayıt listesi doğrulanamadı.")
    try:
        items,total=hb_test_extract(payload,kind)
    except ValueError:
        raise ValueError("Canlı API beklenen liste yapısını döndürmedi. Ham yanıt gösterilmedi.") from None
    if not all(isinstance(item,dict) for item in items):
        raise ValueError("Canlı API kaydı beklenen biçimde değil.")
    return items,total


def hb_live_barcodes(record):
    # Only fields explicitly carrying barcode/GTIN are considered verified candidates.
    values=[]
    for key in ("barcode","gtin","ean","ean13","barcodes"):
        v=hb_test_field(record,key)
        if isinstance(v,list):
            values.extend(v)
        else:
            values.append(v)
    cleaned=[]
    for v in values:
        if isinstance(v,(str,int)) and not isinstance(v,bool):
            v=str(v).strip()
            if v and len(v)<=80 and v not in cleaned:
                cleaned.append(v)
    return cleaned


def hb_live_match_index(rows):
    codes={}
    skus={}
    for row in rows:
        bc=text(row.get("barcode"))
        sku=text(row.get("sku"))
        if bc:
            codes.setdefault(bc,[]).append(row)
        if sku:
            skus.setdefault(sku,[]).append(row)
    return codes,skus


def hb_live_match(barcodes, merchant_sku, index):
    codes,skus=index
    # If several explicit barcode values are present, require every one to resolve
    # to the same unique product before displaying a verified preview.
    if barcodes:
        hits=[codes.get(b,[]) for b in barcodes]
        if any(len(x)>1 for x in hits):
            return "Birden fazla barkod eşleşmesi",None
        if all(len(x)==1 for x in hits):
            rows=[x[0] for x in hits]
            if len({text(x.get("sku")) for x in rows})==1 and text(rows[0].get("sku")):
                return "Barkod eşleşti",rows[0]
            return "Barkodlar çelişiyor",None
        return "Barkod bulunamadı / eksik",None
    seller=text(merchant_sku)
    if not seller:
        return "Barkod ve satıcı SKU yok",None
    hits=codes.get(seller,[])+skus.get(seller,[])
    unique={text(x.get("sku")):x for x in hits if text(x.get("sku"))}
    if len(unique)==1:
        return "Satıcı SKU ile aday (doğrulanmalı)",next(iter(unique.values()))
    if len(unique)>1:
        return "Birden fazla SKU adayı",None
    return "Eşleşme yok",None


# 31.12.2026 — Zühal'in Excel'de açıkça ONAY verdiği 74 kayıt.
# (satıcı SKU, merkez SKU, merkez barkodu, Excel'de satışta, merkez birim adedi)
# Bu liste yalnızca okuma/karşılaştırma içindir; veri tabanı ve pazaryeri yazımı yoktur.
HB_APPROVED_STATUS = "Onaylı eşleşme"
HB_APPROVED_MERCHANT_HASH = '8fa2ddf60388711704a9bb9b4849bb1c33ae611497931448a4ccd3c00d200a55'
HB_APPROVED_MAP = {'HBCV000001F267': ('START 2 YEDEK', 'KD-0860', '7702018578221', False, 1),
 'HBCV000001F26J': ('FUSıON START 8LI', 'KD-0863', '7702018578283', False, 1),
 'HBCV00000OZLN7': ('4578', 'KD-0893', '8006540845950', False, 1),
 'HBCV00000OZLYK': ('CROSS 4 LÜ', 'KD-0895', '8006540846063', False, 1),
 'HBCV00000OZLZ1': ('CORSSYEDEKTEK', 'KD-0894', '8006540846018', True, 1),
 'HBCV00000OZLZ8': ('FLOSS 2 LI', 'KD-0892', '8006540845851', False, 1),
 'HBCV00000TIIX5': ('START 10', 'KD-1026', '8700216392389', False, 1),
 'HBCV000014N05S': ('STAR WARS', 'KD-0817', '4210201387374', False, 1),
 'HBCV00001GM9J3': ('BAMBU BEYAZ', 'KD-0724', '3014260107277', False, 1),
 'HBCV00001GM9J5': ('BAMBU SİYAH', 'KD-0723', '3014260107246', False, 1),
 'HBCV00001OJ6FQ': ('PRİMA ISLAK MENDİL', 'KD-0882', '8006540478158', False, 1),
 'HBCV00001PL50X': ('ELIDOR TURUNCU', 'KD-0927', '8683130022559', False, 1),
 'HBCV00001T77FE': ('DURACELL TURBO MAX 6+2 DURALOCK', 'KD-0833', '5000394150393', True, 1),
 'HBCV000029S57J': ('NIGHTPANTHER', 'KD-1061', '8700216946414', False, 1),
 'HBCV000029S57M': ('BEARGLOVE', 'KD-1065', '8700216986502', False, 1),
 'HBCV00002LN3IG': ('PRO 103 BLACK', 'KD-0821', '4210201427087', False, 1),
 'HBCV00002T9XCM': ('MAKINE TEMIZLEYICI', 'KD-0883', '8006540646243', True, 1),
 'HBCV000031WKHI': ('MAVİ 25 NO', 'KD-0900', '8421225306579', True, 1),
 'HBCV000035ZMRH': ('8421225306555-23', 'KD-0899', '8421225306555', True, 1),
 'HBCV00003VNI9L': ('8720181153617', 'KD-1070', '8720181153617', True, 1),
 'HBCV000053P0ZK': ('DK DENT', 'KD-0992', '8697916018964', False, 1),
 'HBCV00005Q2N7J': ('3 D WHITE 2LI', 'KD-0891', '8006540845721', False, 1),
 'HBCV00006DOIF7': ('PROGLIDE STAND', 'KD-1023', '8700216357227', False, 1),
 'HBCV00006DOJLL': ('TURUNCU', 'KD-1022', '8700216356794', False, 1),
 'HBCV00006XT5ER': ('250', 'KD-0955', '8684350167082', False, 1),
 'HBCV00007HX6O0': ('60Lı GÜNLÜD PED', 'KD-0794', '4015400336709', False, 1),
 'HBCV000081TJ05': ('8700216639484', 'KD-1046', '8700216639484', True, 1),
 'HBCV0000954WS7': ('D103 STARTER', 'KD-1020', '8700216348973', False, 1),
 'HBCV0000AXUBQZ': ('BUKALEMUN', 'KD-1052', '8700216820400', False, 1),
 'HBCV0000D6DKWU': ('8006530101271', 'KD-0878', '8006530101271', False, 1),
 'HBCV0000ITYLNF': ('8681291341410', 'KD-0916', '8681291341410', True, 1),
 'HBV000001D1MC': ('GILLETTE FUSıON YEDEK 8 LI', 'KD-0869', '7702018867059', False, 1),
 'HBV0000039EW9': ('HBV0000039EW9', 'KD-0988', '8697404774723', False, 1),
 'HBV000003MOCR': ('KUMRAL RENK', 'KD-0748', '3600523193363', True, 1),
 'HBV000003MOCV': ('SIYAH', 'KD-0746', '3600523193332', True, 1),
 'HBV000003MOEH': ('REXONA CLINICAL PRO', 'KD-0971', '8690637811593', False, 1),
 'HBV0000047BMD': ('SARı 4 LÜ YDEK', 'KD-0849', '7702018412488', False, 1),
 'HBV00000AJ467': ('CLINICAL ERKEK', 'KD-0970', '8690637811470', False, 1),
 'HBV00000AKS4Y': ('ALTıN KAHVERENGI', 'KD-0749', '3600523388158', False, 1),
 'HBV00000IGM43': ('MAKYAJ TEMIZLEME SUYU', 'KD-0733', '3574661450933', False, 1),
 'HBV00000KHUGK': ('ORAL B ıNC', 'KD-0804', '4210201220718', False, 1),
 'HBV00000LNBBU': ('7702018462513', 'KD-0852', '7702018462513', False, 1),
 'HBV00000LNBC1': ('HBV00000LNBC1', 'KD-0853', '7702018462544', False, 1),
 'HBV00000MKGL2': ('VENUS OLAY SARı KUTU', 'KD-0854', '7702018469765', True, 1),
 'HBV00000MYS2L': ('SKİNQUARDSENDİTİVETEKLİYEDEK', 'KD-0858', '7702018518128', False, 1),
 'HBV00000Q1J3C': ('MAVI KUTU', 'KD-0822', '4210201434962', False, 1),
 'HBV00000QXBH7': ('OLD SPİCEWHİTEWATER', 'KD-1062', '8700216946438', False, 1),
 'HBV00000QXBH9': ('WOLFTHORN', 'KD-1060', '8700216946377', False, 1),
 'HBV00000WCJ9Q': ('PIXAR KUTULU', 'KD-0805', '4210201314639', False, 1),
 'HBV00000WLZV2': ('PROMİNE 2 Lİ MACUN', 'KD-0906', '8681291001451', False, 1),
 'HBV00000YKC6M': ('8001090999191', 'KD-0877', '8006530030465', False, 1),
 'HBV00000ZJAXR': ('LOREAL REVITALIFT TÜP', 'KD-0750', '3600523834365', False, 1),
 'HBV000018XAN5': ('SENSOR 8 YEDEK', 'KD-1054', '8700216873727', True, 1),
 'HBV000019MB93': ('SENSOR YEDEKLİ', 'KD-1053', '8700216873284', False, 1),
 'SGCOSME39413': ('8700216878333', 'KD-1055', '8700216878333', False, 1),
 'SGEI11965': ('FUSION54LÜYEDEK', 'KD-0867', '7702018866984', False, 1),
 'SGEZ9102191': ('NIVEA KREM', 'KD-0760', '4005900008862', False, 1),
 'SGGIL020706': ('GILLETTE MACH 3 MAKINE 3 LÜ', 'KD-0838', '7702018020676', False, 1),
 'SGGIL13284676': ('GILLETTE TURBA MAX YEDEK 4 LÜ', 'KD-0728', '3014260331306', False, 1),
 'SGGIL243531': ('GILLETTE YEDEK TıRAŞ BıCAGı 4 LÜ', 'KD-0726', '3014260243531', False, 1),
 'SGGIL243548': ('MACK 3 8 LI YEDEK', 'KD-1004', '8700216066556', False, 1),
 'SGGIL301744': ('PROGLIDE POWER OZEL SERI', 'KD-0846', '7702018301744', False, 1),
 'SGGIL37155': ('BLUE3MAKINE', 'KD-0839', '7702018037155', False, 1),
 'SGGIL5514': ('FUSıON PROGLIDE 4 YEDEK', 'KD-0842', '7702018085514', False, 1),
 'SGGIL5927': ('FUSıON PROGLıDE POWER 2 LI', 'KD-0844', '7702018085927', False, 1),
 'SGGIL75048933': ('FUSION52LİYEDEK', 'KD-0868', '7702018867011', False, 1),
 'SGGIL8084906': ('7702018084906', 'KD-0841', '7702018084906', False, 1),
 'SGGIL886166': ('VENUS BREEZE + 2 YEDEK', 'KD-0847', '7702018334919', False, 1),
 'SGGIL886364': ('GILLETTE VENUS 4 LÜ', 'KD-0870', '7702018886364', False, 1),
 'SGGIL90656': ('GILETTE FUSıON FLEXBALL MAKINE VE YEDEK', 'KD-0848', '7702018390816', False, 1),
 'SGGIL983483': ('COOL KULLAN AT', 'KD-0850', '7702018457281', False, 1),
 'SGOB782849': ('3014260782849', 'KD-0729', '3014260782849', False, 1),
 'SGSER211236': ('SENSODYN 75 M', 'KD-0907', '8681291001727', False, 1),
 'SGSTKM73386': ('STYLER MAKINE', 'KD-0845', '7702018273386', False, 1)}


def hb_live_approved_map():
    # Aynı Excel onayları başka mağazanın hesabına uygulanmaz.
    merchant, _, _ = hb_live_config()
    return HB_APPROVED_MAP if hashlib.sha256(merchant.casefold().encode()).hexdigest()==HB_APPROVED_MERCHANT_HASH else {}


def hb_approved_center(spec,index):
    seller,sku,barcode,was_active,units=spec
    codes,skus=index
    hits=skus.get(sku,[])
    bc_hits=codes.get(barcode,[])
    if len(hits)!=1 or len(bc_hits)!=1 or text(hits[0].get("barcode"))!=barcode or text(bc_hits[0].get("sku"))!=sku:
        return None
    return hits[0]


def hb_approved_match(hb_sku,seller,barcodes,index,approved):
    spec=approved.get(text(hb_sku))
    if spec is None:
        return None
    expected_seller,sku,barcode,was_active,units=spec
    if not expected_seller or text(seller)!=expected_seller:
        return "Onaylı ilan satış kodu değişmiş / eksik",None,None
    row=hb_approved_center(spec,index)
    if row is None:
        return "Onaylı merkez SKU veya barkod değişmiş / eksik",None,None
    if barcodes and (barcode not in barcodes or any(
            any(text(r.get("sku"))!=sku for r in index[0].get(b,[])) for b in barcodes)):
        return "Onaylı barkod ile API barkodu çelişiyor",None,None
    return HB_APPROVED_STATUS,row,units


def hb_approved_panel(rows):
    approved=hb_live_approved_map()
    st.markdown("### Onaylı ürün eşleştirmeleri")
    if not approved:
        st.warning("Bu mağaza için onaylı Excel eşleştirmesi bulunmuyor. Diğer mağazadaki eşleştirmeler uygulanmaz.")
        return
    index=hb_live_match_index(rows)
    records=[]
    for hb, spec in approved.items():
        seller,sku,barcode,was_active,units=spec
        row=hb_approved_center(spec,index)
        records.append({"Excel durum bilgisi":"Satışta" if was_active else "Satışa kapalı",
            "HB SKU":hb,"Satıcı SKU":seller,"İç SKU":sku,"Barkod":barcode,
            "Merkez ürün adı":row.get("name") if row else None,
            "Güncel merkez stok":row.get("stock") if row else None,
            "1 satışta merkez adet":units,
            "Kontrol":"Merkez stok 0 — kontrol et" if row and hb_bulk_numeric(row.get("stock"),True)==0
                        else "Merkez kaydı doğrulandı" if row else "Merkez SKU/barkod kontrolü gerekli"})
    records.sort(key=lambda x:(x["Excel durum bilgisi"]!="Satışta",x["Kontrol"]!="Merkez stok 0 — kontrol et",text(x["Merkez ürün adı"])))
    a,b,c=st.columns(3)
    a.metric("Onaylı ilan",len(records))
    b.metric("Excel'de satışta",sum(x["Excel durum bilgisi"]=="Satışta" for x in records))
    c.metric("Merkez kaydı doğrulanan",sum(x["Kontrol"]!="Merkez SKU/barkod kontrolü gerekli" for x in records))
    st.caption("Satışta/kapalı bilgisi 31.12.2026 Excel'inden gelir; canlı ilan durumu için envanteri sorgula. Kapalı ilanlar açılmaz. Stoklar ya da fiyatlar değişmez.")
    showing=st.radio("İlanları göster",["Excel'de satışta","Tüm onaylı ilanlar","Excel'de satışa kapalı"],horizontal=True,key="hb_approved_filter")
    visible=[x for x in records if showing=="Tüm onaylı ilanlar" or (showing=="Excel'de satışta" and x["Excel durum bilgisi"]=="Satışta") or (showing=="Excel'de satışa kapalı" and x["Excel durum bilgisi"]=="Satışa kapalı")]
    st.dataframe(pd.DataFrame(visible),hide_index=True,use_container_width=True)
    st.caption("Bu ilk onaylı listenin değiştirilmesi yeni bir onay gerektirir. Onaysız ilanlar otomatik bağlanmaz.")
    st.warning("Otomatik stok eşitleme ve siparişten stok düşme kapalıdır.")


def hb_live_records(items,kind,rows):
    index=hb_live_match_index(rows)
    approved=hb_live_approved_map()
    output=[]
    for item in items:
        if kind=="orders":
            nested=hb_test_field(item,"items","orderItems","lines")
            lines=nested if isinstance(nested,list) and nested else [item]
        else:
            lines=[item]
        for line in lines:
            if not isinstance(line,dict):
                raise ValueError("Canlı API satırı beklenen biçimde değil.")
            seller=hb_test_scalar(line,"merchantSku","sellerSku")
            barcodes=hb_live_barcodes(line)
            hb_sku=hb_test_scalar(line,"hepsiburadaSku","hbSku","sku")
            confirmed=hb_approved_match(hb_sku,seller,barcodes,index,approved)
            units=None
            if confirmed is not None:
                state,match,units=confirmed
            else:
                state,match=hb_live_match(barcodes,seller,index)
            entry={
                "HB SKU":hb_sku,
                "Satıcı SKU":seller,
                "Barkod":", ".join(barcodes) if barcodes else None,
                "Ürün adı":hb_test_scalar(line,"productName","name","title"),
            }
            if kind=="orders":
                entry={"Sipariş no":hb_test_scalar(line,"orderNumber","orderNo") or hb_test_scalar(item,"orderNumber","orderNo"),
                       **entry,"Adet":hb_test_scalar(line,"quantity","qty"),
                       "Durum":hb_test_scalar(line,"status","orderStatus") or hb_test_scalar(item,"status","orderStatus"),
                       "Sipariş tarihi":hb_test_scalar(line,"orderDate","createdDate") or hb_test_scalar(item,"orderDate","createdDate")}
            else:
                entry.update({"HB stoku":hb_test_scalar(line,"availableStock","stock","stockQuantity"),
                              "HB fiyatı (TL)":hb_test_price(line),
                              "Durum":hb_test_scalar(line,"isSalable","salable","status")})
            entry.update({"Merkez eşleşme":state,
                          "İç SKU":match.get("sku") if match else None,
                          "Merkez stok (önizleme)":match.get("stock") if match else None,
                          "1 satışta merkez adet":units})
            if kind=="orders":
                qty=hb_bulk_numeric(entry.get("Adet"),True)
                entry["Merkez adet karşılığı (önizleme)"]=qty*units if qty is not None and units is not None else None
            output.append(entry)
    # Only allowlisted product/order fields; no customer names, addresses, phones or raw responses.
    return output


def hb_live_listing_identity(item):
    listing=hb_test_scalar(item,"listingId","id")
    if listing is not None and str(listing).strip():
        return ("listing",str(listing).strip())
    hb=hb_test_scalar(item,"hepsiburadaSku","hbSku","sku")
    seller=hb_test_scalar(item,"merchantSku","sellerSku")
    if hb is not None and seller is not None and str(hb).strip() and str(seller).strip():
        return ("pair",str(hb).strip(),str(seller).strip())
    # Without reliable identifiers compare exact record fingerprints, not guessed SKU.
    return ("fingerprint",hashlib.sha256(json.dumps(item,sort_keys=True,ensure_ascii=False).encode("utf-8")).hexdigest())


def hb_bulk_numeric(value,integer=False):
    if value is None or isinstance(value,bool):
        return None
    try:
        d=Decimal(str(value).strip().replace(",","."))
        if not d.is_finite() or d<0 or d>Decimal("9999999999.99") or (integer and d!=d.to_integral_value()):
            return None
        return int(d) if integer else d.quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)
    except (InvalidOperation,ValueError,TypeError):
        return None


def hb_bulk_comparison(items,rows):
    records=hb_live_records(items,"listings",rows)
    central={}
    for row in rows:
        central.setdefault(text(row.get("sku")),[]).append(row)
    for r in records:
        matches=central.get(text(r.get("İç SKU")),[])
        row=matches[0] if len(matches)==1 else None
        r["Merkez ürün adı"]=row.get("name") if row else None
        r["Merkez HB fiyatı (TL)"]=row.get("hepsiburada") if row else None
        r["Stok farkı (HB - merkez)"]=None
        r["Fiyat farkı (HB - merkez TL)"]=None
        if row and r["Merkez eşleşme"]==HB_APPROVED_STATUS:
            hb_stock=hb_bulk_numeric(r.get("HB stoku"),True)
            center_stock=hb_bulk_numeric(row.get("stock"),True)
            if hb_stock is not None and center_stock is not None:
                r["Stok farkı (HB - merkez)"]=hb_stock-center_stock
            hb_price=hb_bulk_numeric(r.get("HB fiyatı (TL)"))
            center_price=hb_bulk_numeric(row.get("hepsiburada"))
            if hb_price is not None and center_price is not None:
                r["Fiyat farkı (HB - merkez TL)"]=float(hb_price-center_price)
    return records


def hb_live_fetch_all_listings(rows,progress=None):
    """Manual paginated GET. A partial scan is explicitly flagged and never returned as complete."""
    import time
    limit=50
    max_pages=200
    seen=set()
    records=[]
    offset=0
    expected=None
    total_consistent=True
    finished=False
    reason=None
    pages=0
    started=time.monotonic()
    for page in range(max_pages):
        if page and time.monotonic()-started>240:
            reason="Tarama zaman sınırına ulaştı; sonuçlar kısmi."
            break
        try:
            items,total=hb_live_extract(hb_live_get("listings",offset,limit),"listings")
        except ValueError as exc:
            reason=str(exc)
            break
        except Exception:
            reason="Sayfa okunamadı; sonuçlar kısmi."
            break
        pages+=1
        if total is not None:
            if expected is None:
                expected=total
            elif expected!=total:
                total_consistent=False
        if len(items)>limit:
            reason="API istenen sayfa boyutunu aştı; eksiksiz tarama doğrulanamadı."
            break
        if not items:
            if expected is not None and offset!=expected:
                reason="API boş sayfa döndürdü ancak bildirilen toplamla alınan kayıt sayısı eşleşmedi."
            else:
                finished=True
            break
        fresh=[]
        repeated=False
        for item in items:
            ident=hb_live_listing_identity(item)
            if ident in seen:
                repeated=True
                continue
            seen.add(ident)
            fresh.append(item)
        try:
            records.extend(hb_bulk_comparison(fresh,rows))
        except Exception:
            reason="Ürün karşılaştırması tamamlanamadı; sonuçlar kısmi."
            break
        offset+=len(items)
        if progress:
            progress(len(records),expected,pages)
        if repeated:
            reason="Sayfalar arasında/yinelenen kayıt bulundu; envanter değişmiş olabilir. Tam liste doğrulanamadı."
            break
        if not total_consistent:
            reason="Tarama sırasında API toplam kayıt sayısı değişti. Tam liste doğrulanamadı."
            break
        if expected is not None:
            if offset>expected:
                reason="API toplam kayıt sayısıyla dönen kayıt sayısı tutarsız."
                break
            if offset==expected:
                finished=True
                break
        elif len(items)<limit:
            finished=True
            break
        if page+1<max_pages:
            time.sleep(0.75)
    if not finished and reason is None:
        reason="Tek taramada en fazla 200 sayfa / 10.000 kayıt okunur; sonuçlar kısmi."
    if finished and expected is not None and len(records)!=expected:
        finished=False
        reason="Alınan benzersiz kayıt sayısı API toplamıyla eşleşmedi."
    return {"records":records,"total":expected,"complete":finished,"reason":reason,"pages":pages,
            "fetched_at":datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M:%S")}


def hb_bulk_excel(report):
    out=io.BytesIO()
    source=pd.DataFrame(report["records"])
    info=pd.DataFrame([
        {"Bilgi":"Tarama durumu","Değer":"Tam" if report["complete"] else "Kısmi - "+str(report["reason"] or "")},
        {"Bilgi":"API toplam kayıt","Değer":report["total"] if report["total"] is not None else "Belirtilmedi"},
        {"Bilgi":"Okunan kayıt","Değer":len(report["records"])},
        {"Bilgi":"Türkiye saati","Değer":report["fetched_at"]},
        {"Bilgi":"Not","Değer":"Salt okunur karşılaştırma. Yalnız onaylı eşleşmeler için fark hesaplandı; stok veya fiyat değiştirilmedi."},
    ])
    with pd.ExcelWriter(out,engine="openpyxl") as writer:
        source.to_excel(writer,sheet_name="HB_Karsilastirma",index=False)
        info.to_excel(writer,sheet_name="Tarama_Bilgisi",index=False)
        for ws in writer.sheets.values():
            ws.freeze_panes="A2"
            ws.auto_filter.ref=ws.dimensions
            for column in ws.columns:
                for cell in column:
                    if isinstance(cell.value,str) and cell.data_type=="f":
                        cell.data_type="s"
                ws.column_dimensions[column[0].column_letter].width=min(45,max(14,max(len(str(c.value or "")) for c in column)+2))
    return out.getvalue()


def hb_live_bulk_panel(rows):
    st.markdown("### Tüm Hepsiburada envanteri")
    st.caption("Aktif ve pasif listelemeler, API'nin döndürdüğü kapsamda sayfa sayfa okunur. Ürünler merkez depoya eklenmez, stok veya fiyat değişmez.")
    result_key="hb_live_bulk_report_v2"
    if st.button("Tüm ürünleri getir ve karşılaştır",type="primary",key="hb_live_bulk_run"):
        st.session_state.pop(result_key,None)
        progress_bar=st.progress(0,text="Hepsiburada envanteri okunuyor...")
        def update_progress(count,total,pages):
            pct=min(0.99,count/total) if total and total>0 else min(0.95,pages/200)
            progress_bar.progress(pct,text=f"{count} kayıt okundu"+(f" / {total}" if total is not None else "")+f" · {pages} sayfa")
        try:
            st.session_state[result_key]=hb_live_fetch_all_listings(rows,update_progress)
        except Exception:
            st.error("Envanter taraması tamamlanamadı. Merkez kayıtlar değiştirilmedi.")
        finally:
            progress_bar.empty()
    saved=st.session_state.get(result_key)
    if saved is None:
        return
    records=saved["records"]
    if saved["complete"]:
        st.success("API listelemesinin tamamı okundu." if saved["total"] is not None else "Son sayfaya ulaşıldı; API toplam kayıt sayısı bildirmedi.")
    else:
        st.warning("Kısmi tarama — "+str(saved["reason"] or "Tam liste doğrulanamadı.")+" Yeniden sorgulamadan bu sonucu eksiksiz kabul etme.")
    a,b,c,d=st.columns(4)
    a.metric("Okunan listeleme",len(records))
    b.metric("API toplam kayıt",saved["total"] if saved["total"] is not None else "Belirtilmedi")
    matched=sum(r["Merkez eşleşme"]==HB_APPROVED_STATUS for r in records)
    candidates=sum(r["Merkez eşleşme"] in ("Barkod eşleşti","Satıcı SKU ile aday (doğrulanmalı)") for r in records)
    c.metric("Onaylı eşleşme",matched)
    d.metric("Onaysız aday",candidates)
    st.caption(f"Diğer/eşleşmeyen: {len(records)-matched-candidates} · {saved['pages']} sayfa · {saved['fetched_at']} (Türkiye saati).")
    if not records:
        return
    st.caption("Farklar yalnız onaylı eşleşmelerde hesaplanır; pozitif fark Hepsiburada'da daha yüksek değer anlamına gelir. Onaysız adaylar bağlanmaz.")
    st.download_button("Tüm karşılaştırmayı Excel indir",data=hb_bulk_excel(saved),
                       file_name="hepsiburada_karsilastirma"+("_kismi" if not saved["complete"] else "")+".xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",key="hb_live_bulk_excel")
    mode=st.selectbox("Göster",["Tümü","Onaylı eşleşmeler","Onaysız barkod adayları","SKU adayları","Diğer / eşleşmeyenler","Stok farkı olanlar","Fiyat farkı olanlar"],key="hb_live_bulk_filter_v2")
    query=st.text_input("Ürün adı, barkod veya SKU ara",key="hb_live_bulk_search").strip().casefold()
    visible=[]
    for r in records:
        category=r["Merkez eşleşme"]
        if mode=="Onaylı eşleşmeler" and category!=HB_APPROVED_STATUS:continue
        if mode=="Onaysız barkod adayları" and category!="Barkod eşleşti":continue
        if mode=="SKU adayları" and category!="Satıcı SKU ile aday (doğrulanmalı)":continue
        if mode=="Diğer / eşleşmeyenler" and category in (HB_APPROVED_STATUS,"Barkod eşleşti","Satıcı SKU ile aday (doğrulanmalı)"):continue
        if mode=="Stok farkı olanlar" and r["Stok farkı (HB - merkez)"] in (None,0):continue
        if mode=="Fiyat farkı olanlar" and r["Fiyat farkı (HB - merkez TL)"] in (None,0):continue
        if query and not any(query in text(r.get(k)).casefold() for k in ("HB SKU","Satıcı SKU","Barkod","Ürün adı","Merkez ürün adı","İç SKU")):continue
        visible.append(r)
    st.caption(f"Gösterilen: {len(visible)} kayıt")
    st.dataframe(pd.DataFrame(visible),hide_index=True,use_container_width=True)
    st.caption("Bu rapor anlık bir senkronizasyon değildir: sayfalar sırayla okunur. Onay listesi uygulamada kayıtlıdır; sorgu hiçbir ürün, stok veya fiyatı değiştirmez.")


# Canlı deneme: yalnız Zühal'in seçtiği tek ürün, 650 TL ve 1 adet.
# Diğer ilanlar, merkez depo, fiyat kartı ve siparişler bu bölümde değiştirilmez.
HB_PILOT_SKU = "SGCOSME39413"
HB_PILOT_SELLER = "8700216878333"
HB_PILOT_CENTER = "KD-1055"
HB_PILOT_PRICE = Decimal("650.00")
HB_PILOT_STOCK = 1


@st.cache_resource
def hb_pilot_state():
    import threading
    # Aynı uygulama sürecindeki sekmeler/oturumlar ikinci gönderimi engeller.
    # Sunucu yeniden başlarsa tekrar göndermeden HB panelinden önceki işlemi kontrol et.
    return {"lock":threading.Lock(),"inventory":None,"activate":None,"verified":None}


def hb_pilot_bool(value):
    if isinstance(value,bool):
        return value
    if isinstance(value,str):
        v=value.strip().casefold()
        if v in ("true","false"):
            return v=="true"
    return None


def hb_pilot_api(action,upload_id=None):
    merchant,secret,agent=hb_live_config()
    if hashlib.sha256(merchant.casefold().encode()).hexdigest()!=HB_APPROVED_MERCHANT_HASH:
        raise ValueError("Deneme yalnız onaylı canlı mağazada yapılabilir.")
    url=HB_LIVE_ENDPOINTS["listings"]+merchant
    method,body="GET",None
    if action=="read":
        url+="?"+urlencode({"offset":0,"limit":10,"hbSkuList":HB_PILOT_SKU})
    elif action=="send":
        url+="/inventory-uploads"
        method="POST"
        body=json.dumps([{"HepsiburadaSku":HB_PILOT_SKU,"MerchantSku":HB_PILOT_SELLER,
                          "AvailableStock":HB_PILOT_STOCK,"Price":float(HB_PILOT_PRICE)}]).encode("utf-8")
    elif action=="status":
        try:
            upload_id=str(uuid.UUID(str(upload_id)))
        except (ValueError,TypeError,AttributeError):
            raise ValueError("Geçerli takip kimliği bulunamadı.") from None
        url+="/inventory-uploads/id/"+upload_id
    elif action=="activate":
        url+="/sku/"+HB_PILOT_SKU+"/activate"
        method="POST"
        body=b"{}"
    else:
        raise ValueError("Bu canlı deneme işlemine izin verilmiyor.")
    auth=base64.b64encode((merchant+":"+secret).encode("utf-8")).decode("ascii")
    req=Request(url,method=method,data=body,headers={"Authorization":"Basic "+auth,
        "User-Agent":agent,"Accept":"application/json","Content-Type":"application/json"})
    try:
        with build_opener(NoRedirect()).open(req,timeout=25) as resp:
            status=int(resp.status)
            if not 200<=status<300 or (method=="GET" and status!=200):
                raise ValueError(f"Canlı servis HTTP {status} döndürdü. Sonuç kontrol edilmeden yeniden gönderme.")
            raw=resp.read(1024*1024+1)
        if len(raw)>1024*1024:
            raise ValueError("Canlı yanıt çok büyük; sonuç doğrulanamadı.")
        try:
            payload=json.loads(raw) if raw else None
        except (json.JSONDecodeError,UnicodeDecodeError):
            if method=="GET":
                raise ValueError("Canlı okuma yanıtı doğrulanamadı.") from None
            # POST işlenmiş olabilir, tekrar gönderme; liste sorgusuyla kontrol et.
            payload=None
        if isinstance(payload,dict):
            check={str(k).casefold():v for k,v in payload.items()}
            # Takip sonuçlarında errors/priceValidations ayrıca denetlenir.
            if action not in ("status","read") and (check.get("success") is False or check.get("issuccess") is False or check.get("error") not in (None,"",False,[],{}) or check.get("errors") not in (None,"",False,[],{})):
                raise ValueError("Canlı servis hata bildirdi. Yeniden göndermeden sonucu kontrol et.")
        return status,payload
    except HTTPError as exc:
        code=int(exc.code)
        exc.close()
        raise ValueError(f"Canlı deneme servisi HTTP {code} döndürdü. Sonucu kontrol etmeden yeniden gönderme.") from None
    except (URLError,TimeoutError,OSError):
        raise ValueError("Canlı isteğin sonucu belirsiz. Hepsiburada panelini kontrol et; yeniden gönderme.") from None


def hb_pilot_current(rows):
    approved=hb_live_approved_map()
    spec=approved.get(HB_PILOT_SKU)
    if spec!=(HB_PILOT_SELLER,HB_PILOT_CENTER,HB_PILOT_SELLER,False,1):
        raise ValueError("Seçilen ürünün onaylı barkod/SKU kaydı doğrulanamadı.")
    _,payload=hb_pilot_api("read")
    items,total=hb_live_extract(payload,"listings")
    if len(items)!=1 or (total is not None and total!=1):
        raise ValueError("Tek ilanlı sorgu doğrulanamadı; canlı değişiklik engellendi.")
    item=items[0]
    hb=hb_test_scalar(item,"hepsiburadaSku","hbSku","sku")
    seller=hb_test_scalar(item,"merchantSku","sellerSku")
    if text(hb)!=HB_PILOT_SKU or text(seller)!=HB_PILOT_SELLER:
        raise ValueError("Sorgu beklenen tek HB SKU ve satıcı stok kodunu döndürmedi.")
    result=hb_approved_match(hb,seller,hb_live_barcodes(item),hb_live_match_index(rows),approved)
    if not result or result[0]!=HB_APPROVED_STATUS or result[1] is None or result[2]!=1:
        raise ValueError("Merkez barkod veya SKU eşleşmesi doğrulanamadı.")
    row=result[1]
    stock=hb_bulk_numeric(hb_test_scalar(item,"availableStock","stock","stockQuantity"),True)
    price=hb_bulk_numeric(hb_test_price(item))
    center=hb_bulk_numeric(row.get("stock"),True)
    salable=hb_pilot_bool(hb_test_scalar(item,"isSalable","salable"))
    if stock is None or price is None or center is None or salable is None:
        raise ValueError("Güncel HB stok, fiyat, satış durumu veya merkez stok bilgisi eksik.")
    locked=any(hb_pilot_bool(hb_test_scalar(item,k)) is True for k in ("isLocked","isFrozen","isBlocked","isSuspended"))
    lock_reason=hb_test_scalar(item,"lockReason","lockingReason","freezeReason")
    if lock_reason not in (None,"",0,False,"None","NoLock","NotLocked"):
        locked=True
    promos=[]
    for key in ("discountedPrice","discountedListingPrice","campaignPrice"):
        raw=hb_test_scalar(item,key)
        if raw is None:
            continue
        d=hb_bulk_numeric(raw)
        if d is None or (d>0 and d!=price):
            promos.append(key)
    return {"stock":stock,"price":str(price),"salable":salable,"center":center,
            "name":text(row.get("name")),"locked":locked,"promo":bool(promos)}


def hb_pilot_ready(current):
    return (current["stock"]==0 and current["salable"] is False and current["center"]>=1
            and Decimal(current["price"])!=HB_PILOT_PRICE
            and not current["locked"] and not current["promo"])


def hb_pilot_target(current):
    return current["stock"]==HB_PILOT_STOCK and Decimal(current["price"])==HB_PILOT_PRICE


def hb_pilot_display(current):
    a,b,c=st.columns(3)
    a.metric("Hepsiburada stok",current["stock"])
    b.metric("Hepsiburada fiyatı",f"{Decimal(current['price']):,.2f} TL")
    c.metric("Güncel merkez stok",current["center"])
    st.write("Hepsiburada satış durumu: **"+("Satışta" if current["salable"] else "Satışa kapalı") + "**")
    if current["locked"]:
        st.warning("İlanda kilit bilgisi var. Kilit otomatik kaldırılmaz.")
    if current["promo"]:
        st.warning("Fiyat kampanyası / indirim bilgisi bulundu. Gönderim engellendi.")


def hb_pilot_verify(state):
    # Önce yükleme takip sonucu, ardından gerçek liste durumu ayrı sorgulanır.
    attempt=state["inventory"]
    result=None
    status_error=None
    if attempt and attempt.get("upload_id"):
        try:
            _,payload=hb_pilot_api("status",attempt["upload_id"])
            result=hb_test_inventory_result(payload,attempt["upload_id"])
        except ValueError as exc:
            status_error=str(exc)
    current=hb_pilot_current(fetch_rows(get_supabase()))
    return {"current":current,"result":result,"status_error":status_error}


def hb_pilot_panel(rows):
    st.subheader("Tek ürün canlı satış denemesi")
    st.warning("GERÇEK HEPSİBURADA MAĞAZASI. Bu işlem satışa açılabilir ve gerçek müşteri sipariş verebilir. Otomatik stok düşme ve diğer pazaryerlerinde eşitleme kapalıdır.")
    st.write("**Gillette Simply Venus 3 — 650,00 TL · 1 adet**")
    st.caption("HB SKU: "+HB_PILOT_SKU+" · Barkod: "+HB_PILOT_SELLER)
    state=hb_pilot_state()
    if not state["inventory"]:
        if st.button("Ürünün canlı durumunu kontrol et",key="hb_pilot_read",type="primary"):
            st.session_state.pop("hb_pilot_preview",None)
            try:
                st.session_state["hb_pilot_preview"]=hb_pilot_current(fetch_rows(get_supabase()))
            except ValueError as exc:
                st.error(str(exc))
            except Exception:
                st.error("Ürün doğrulanamadı; hiçbir değişiklik gönderilmedi.")
        preview=st.session_state.get("hb_pilot_preview")
        if not preview:
            return
        hb_pilot_display(preview)
        if not hb_pilot_ready(preview):
            st.warning("Deneme için ilan sıfır stoklu, satışa kapalı, kilitsiz ve kampanyasız olmalı; merkezde ürün bulunmalı. Fiyat zaten 650 TL ise önceki deneme ihtimali nedeniyle yeni gönderim engellenir. Hepsiburada panelini kontrol et.")
            return
        st.write("**Gönderilecek:** 1 adet stok, 650,00 TL fiyat.")
        physical=st.checkbox("Fiziksel olarak en az 1 paket ayırdım; 1 makine + 3 yedek (takılı başlıkla toplam 4) ilanını ve barkodu doğruladım.",key="hb_pilot_physical")
        confirm=st.checkbox("Yalnız bu ilanda 650 TL ve 1 adet gerçek satışa izin veriyorum. Sipariş gelirse depodan manuel düşeceğim.",key="hb_pilot_confirm")
        if st.button("650 TL / 1 adet gönder",type="primary",disabled=not (physical and confirm),key="hb_pilot_send"):
            with state["lock"]:
                if state["inventory"] is not None:
                    st.warning("Bu uygulama sürecinde daha önce istek gönderildi. Yeniden gönderme.")
                    return
                try:
                    fresh=hb_pilot_current(fetch_rows(get_supabase()))
                    if fresh!=preview or not hb_pilot_ready(fresh):
                        st.session_state.pop("hb_pilot_preview",None)
                        raise ValueError("Ürün veya merkez stok bilgisi değişmiş; yeniden kontrol et.")
                except ValueError as exc:
                    st.error(str(exc));return
                except Exception:
                    st.error("Gönderim öncesi doğrulama başarısız; hiçbir değişiklik gönderilmedi.");return
                # POST öncesinde işaretle: zaman aşımında tekrar göndermeyi engelle.
                attempt={"http":None,"upload_id":None,"error":None}
                state["inventory"]=attempt
                try:
                    status,payload=hb_pilot_api("send")
                    attempt["http"]=status
                    attempt["upload_id"]=hb_test_inventory_upload_id(payload)
                except ValueError as exc:
                    attempt["error"]=str(exc)
                except Exception:
                    attempt["error"]="Gönderim sonucu belirsiz. Hepsiburada panelini kontrol et; yeniden gönderme."
            st.rerun()
        return
    attempt=state["inventory"]
    if attempt.get("http"):
        st.info(f"Stok/fiyat isteği HTTP {attempt['http']} ile yanıtlandı. Bu tek başına satışa açıldığı anlamına gelmez.")
    if attempt.get("upload_id"):
        st.caption("Inventory Upload ID")
        st.code(attempt["upload_id"])
    if attempt.get("error"):
        st.warning(attempt["error"])
    if state["activate"]:
        if state["activate"]["http"]:
            st.info(f"Satışa açma isteği HTTP {state['activate']['http']} ile yanıtlandı.")
        if state["activate"]["error"]:
            st.warning(state["activate"]["error"])
    if st.button("Canlı sonucu doğrula",type="primary",key="hb_pilot_verify"):
        with state["lock"]:
            state["verified"]=None
            try:
                state["verified"]=hb_pilot_verify(state)
            except ValueError as exc:
                st.error(str(exc))
            except Exception:
                st.error("Canlı sonuç sorgulanamadı. Yeniden gönderme.")
    check=state["verified"]
    if check:
        current=check["current"]
        result=check["result"]
        hb_pilot_display(current)
        if check.get("status_error"):
            st.warning("Takip sonucu henüz doğrulanamadı: "+check["status_error"])
        if result:
            st.caption("Stok/fiyat yükleme durumu: "+result["status"])
            if result["issue"]:
                st.warning("Güncellemede hata veya fiyat doğrulama uyarısı var. Yeniden gönderme.")
        if hb_pilot_target(current) and current["salable"] and not current["locked"] and not current["promo"]:
            st.success("Hepsiburada canlı API: ilan satışta, stok 1, fiyat 650 TL olarak doğrulandı. Müşteriye görünen kampanyalı fiyatı ayrıca panelde kontrol et.")
        elif hb_pilot_target(current) and not current["salable"] and result and result["done"] and not current["locked"] and not current["promo"] and current["center"]>=1 and not state["activate"]:
            st.info("Stok ve fiyat doğrulandı, ilan hâlâ satışa kapalı.")
            activate=st.checkbox("Yalnız bu ilanı gerçek müşterilere satışa açmayı onaylıyorum.",key="hb_pilot_activate_confirm")
            if st.button("Bu tek ilanı satışa aç",type="primary",disabled=not activate,key="hb_pilot_activate"):
                with state["lock"]:
                    if state["activate"]:
                        st.warning("Satışa açma isteği daha önce gönderildi; tekrar gönderme.");return
                    try:
                        fresh=hb_pilot_verify(state)
                        live=fresh["current"]
                        if live!=current or not fresh["result"] or not fresh["result"]["done"] or not hb_pilot_target(live) or live["salable"] or live["center"]<1 or live["locked"] or live["promo"]:
                            raise ValueError("Güncel ilan veya takip durumu değişmiş. Satışa açma isteği gönderilmedi.")
                    except ValueError as exc:
                        st.error(str(exc));return
                    except Exception:
                        st.error("Canlı durum doğrulanamadı. Satışa açma isteği gönderilmedi.");return
                    activation={"http":None,"error":None}
                    state["activate"]=activation
                    state["verified"]=None
                    try:
                        status,_=hb_pilot_api("activate")
                        activation["http"]=status
                    except ValueError as exc:
                        activation["error"]=str(exc)
                    except Exception:
                        activation["error"]="Satışa açma sonucu belirsiz. Panelden kontrol et; yeniden gönderme."
                st.rerun()
        else:
            st.warning("Satışa açık 1 adet / 650 TL henüz doğrulanmadı. Satış veya farklı bir değişiklik olmuş olabilir. Siparişleri ve HB panelini kontrol et; yeniden stok gönderme.")
    st.caption("Bu uygulama sürecinde tek stok/fiyat gönderimi ve gerekirse tek açık onaylı aktivasyon yapılır. Sunucu yeniden başlarsa tekrar işlem yapmadan önce HB panelini kontrol et. Testi bitirmek için gerekirse ilanı HB satıcı panelinden satışa kapat. Merkez depo ve diğer satış kanalları değiştirilmez.")


def hepsiburada_live_page(rows):
    st.subheader("Hepsiburada Canlı")
    st.info("CANLI MAĞAZA — genel listeleme ve sipariş ekranları salt okunur. Yalnız tek ürün satış denemesi ayrı açık onayla HB stok/fiyat veya ilan durumunu değiştirebilir; merkez depo değişmez.")
    try:
        hb_live_config()
    except ValueError as exc:
        st.warning(str(exc))
        return
    st.caption("Canlı bağlantı bilgileri tanımlı. Entegratör yetkisi yalnız sorguyla doğrulanır; anahtarlar gösterilmez.")
    mode=st.radio("İşlem",["Onaylı eşleştirmeler","Canlı envanteri listele","Tüm ürünleri listele","Paketlenecek siparişleri listele","Tek ürün canlı denemesi"],horizontal=True,key="hb_live_mode_v3")
    if mode=="Tek ürün canlı denemesi":
        hb_pilot_panel(rows)
        return
    if mode=="Onaylı eşleştirmeler":
        hb_approved_panel(rows)
        return
    if mode=="Tüm ürünleri listele":
        hb_live_bulk_panel(rows)
        return
    kind="listings" if mode=="Canlı envanteri listele" else "orders"
    a,b=st.columns(2)
    offset=a.number_input("Atlanacak kayıt sayısı",min_value=0,max_value=100000,value=0,step=20,key="hb_live_offset_"+kind)
    limit=b.selectbox("Bir sayfadaki kayıt sayısı",[10,20,50],index=1,key="hb_live_limit_"+kind)
    st.caption("Yalnızca seçilen sayfa okunur. "+("Ödemesi tamamlanmış, paketlenecek kalemler; geçmiş tüm siparişler değil." if kind=="orders" else "Barkod veya satıcı SKU üzerinden merkez depo karşılaştırması yapılır."))
    signature=(kind,int(offset),int(limit))
    result_key="hb_live_read_result_v2_"+kind
    if st.button("Canlı bağlantıyı test et ve listele",type="primary",key="hb_live_fetch_"+kind):
        st.session_state.pop(result_key,None)
        with st.spinner("Hepsiburada canlı hesabı okunuyor..."):
            try:
                payload=hb_live_get(kind,int(offset),int(limit))
                items,total=hb_live_extract(payload,kind)
                records=hb_live_records(items,kind,rows)
                st.session_state[result_key]={"signature":signature,"count":len(items),"total":total,
                    "records":records,"fetched_at":datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M:%S")}
            except ValueError as exc:
                st.error(str(exc))
            except Exception:
                st.error("Canlı okuma sonucu doğrulanamadı. Hiçbir veri değiştirilmedi.")
    saved=st.session_state.get(result_key)
    if not saved or saved.get("signature")!=signature:
        return
    st.success("Hepsiburada canlı API okuma bağlantısı başarılı.")
    a,b=st.columns(2)
    a.metric("Bu sayfada gelen kayıt",saved["count"])
    b.metric("API toplam kayıt bilgisi",saved["total"] if saved["total"] is not None else "Belirtilmedi")
    st.caption("Son sorgu: "+saved["fetched_at"]+" · Türkiye saati")
    records=saved["records"]
    if records:
        matches=sum(r["Merkez eşleşme"]==HB_APPROVED_STATUS for r in records)
        candidates=sum(r["Merkez eşleşme"] in ("Barkod eşleşti","Satıcı SKU ile aday (doğrulanmalı)") for r in records)
        st.caption(f"Onaylı eşleşme: {matches} · Onaysız aday: {candidates} · Diğer: {len(records)-matches-candidates}. Bu sonuçlar yalnızca önizlemedir.")
        unmatched=st.checkbox("Sadece onaylı eşleşmesi olmayanları göster",key="hb_live_unmatched_v2_"+kind)
        visible=[r for r in records if not unmatched or r["Merkez eşleşme"]!=HB_APPROVED_STATUS]
        st.dataframe(pd.DataFrame(visible),hide_index=True,use_container_width=True)
    else:
        st.info("Bu sayfada kayıt bulunamadı.")
    st.caption("Otomatik stok düşme ve pazaryeri stok güncellemesi kapalıdır.")


# Bizim Hesap: yalnızca resmi dokümandaki okuma servisleri.
# https://apidocs.bizimhesap.com/products
# https://apidocs.bizimhesap.com/warehouses
BIZIMHESAP_READ_URLS = {
    "products": "https://uygulama.bizimhesap.com/api/b2b/products",
    "warehouses": "https://bizimhesap.com/api/b2b/warehouses",
}
# Bu değer resmi API dokümanında herkese açık olarak yayımlanmıştır.
BIZIMHESAP_DOCUMENTED_KEY = "BZMHB2B724018943908D0B82491F203F"


def bizimhesap_read_token():
    # FirmID'nin Token başlığında geçerli olup olmadığı test edilmelidir.
    # Destek ayrı bir okuma tokeni verirse o değer kullanılabilir.
    try:
        value = st.secrets.get("BIZIMHESAP_READ_TOKEN") or st.secrets["BIZIMHESAP_FIRM_ID"]
    except Exception:
        raise ValueError("Streamlit Secrets bölümünde BIZIMHESAP_FIRM_ID tanımlı olmalıdır.") from None
    if not isinstance(value, str) or not value.strip() or len(value) > 1024 or any(c in value for c in "\r\n"):
        raise ValueError("Bizim Hesap bağlantı bilgisi geçersiz. Secrets bölümünü kontrol et.")
    return value.strip()


def bizimhesap_read_count(payload, kind):
    # API hatasını başarı olarak göstermemek için yalnızca açık liste yanıtları kabul edilir.
    if isinstance(payload, list):
        if not all(isinstance(x, dict) for x in payload):
            raise ValueError("Okuma servisi beklenen liste biçimini döndürmedi.")
        return len(payload)
    if not isinstance(payload, dict):
        raise ValueError("Okuma servisi beklenen yanıt biçimini döndürmedi.")
    data = {str(k).lower(): v for k, v in payload.items()}
    if data.get("error") not in (None, "", False, [], {}) or data.get("errors") not in (None, "", False, [], {}) or data.get("success") is False or data.get("issuccess") is False:
        raise ValueError("Bizim Hesap okuma işlemini onaylamadı. FirmID'nin okuma tokeni olup olmadığını destek ekibiyle doğrula.")
    for key in (kind, "data", "items", "result", "records", "list"):
        if isinstance(data.get(key), list):
            return bizimhesap_read_count(data[key], kind)
        if isinstance(data.get(key), dict):
            nested = {str(k).lower(): v for k, v in data[key].items()}
            if any(isinstance(nested.get(k), list) for k in (kind, "items", "records", "list")):
                return bizimhesap_read_count(data[key], kind)
    raise ValueError("Sunucu yanıt verdi fakat liste sonucu doğrulanamadı. Yanıt biçimi kontrol edilmeli.")


def bizimhesap_read(kind):
    if kind not in BIZIMHESAP_READ_URLS:
        raise ValueError("Desteklenmeyen okuma işlemi.")
    token = bizimhesap_read_token()
    req = Request(BIZIMHESAP_READ_URLS[kind], method="GET", headers={
        "Key": BIZIMHESAP_DOCUMENTED_KEY,
        "Token": token,
        "Accept": "application/json",
    })
    try:
        # Kimlik bilgileri farklı bir adrese gönderilmemelidir.
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            if response.status != 200:
                raise ValueError("Okuma servisi başarılı HTTP yanıtı vermedi.")
            raw = response.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError("Yanıt izin verilen boyutu aştı. Hiçbir kayıt değiştirilmedi.")
    except HTTPError as exc:
        status = int(exc.code)
        if status in (401, 403):
            raise ValueError(f"Okuma yetkisi doğrulanamadı (HTTP {status}). Bizim Hesap desteğinden okuma tokeni ve Key bilgisini teyit et.") from None
        raise ValueError(f"Okuma servisi HTTP {status} döndürdü. Hiçbir kayıt değiştirilmedi.") from None
    except (URLError, TimeoutError, OSError):
        raise ValueError("Bizim Hesap okuma servisine ulaşılamadı. Daha sonra tekrar deneyebilirsin.") from None
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError("Okuma servisi JSON liste yanıtı vermedi. Bağlantı doğrulanamadı.") from None
    return bizimhesap_read_count(payload, kind)


def bizimhesap_support_report(kind):
    """Read-only reproduction of the existing GET, with a sendable redacted report."""
    from ipaddress import ip_address
    from urllib.parse import quote, quote_plus, urlsplit, urlunsplit
    from html import unescape
    if kind not in BIZIMHESAP_READ_URLS:
        raise ValueError("Desteklenmeyen okuma işlemi.")
    token = bizimhesap_read_token()
    secrets = {token}
    for name in ("BIZIMHESAP_FIRM_ID", "BIZIMHESAP_READ_TOKEN", "BIZIMHESAP_API_KEY"):
        try:
            value = st.secrets.get(name)
            if isinstance(value, str) and value.strip():
                secrets.add(value.strip())
        except Exception:
            pass
    variants = set()
    for value in secrets:
        variants.update((value, quote(value, safe=""), quote_plus(value),
                         base64.b64encode(value.encode("utf-8")).decode("ascii")))
    variants = sorted((x for x in variants if x), key=len, reverse=True)

    def redact(value):
        s = str(value)
        for private in variants:
            s = s.replace(private, "[GİZLENDİ]")
        s = re.sub(r'(?i)(\b(?:token|authorization|api[_ -]?key|firm[_ -]?id|password|secret)\b\s*["\']?\s*[:=]\s*)["\']?[^\s,;{}<>\]\["\']+', r'\1[GİZLENDİ]', s)
        s = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [GİZLENDİ]", s)
        s = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[E-POSTA GİZLENDİ]", s)
        return s[:4000]

    def safe_headers(headers):
        choices = ("Content-Type", "Date", "Server", "CF-Ray", "X-Request-ID",
                   "X-Correlation-ID", "Retry-After", "Location")
        clean = {}
        for key in choices:
            v = headers.get(key) if headers else None
            if v is None:
                continue
            if key == "Location":
                try:
                    parts = urlsplit(v)
                    # Do not export query, fragment, or embedded HTTP credentials.
                    host = parts.hostname or ""
                    v = urlunsplit((parts.scheme, host, parts.path, "", ""))
                except ValueError:
                    v = "[YÖNLENDİRME ADRESİ GİZLENDİ]"
            clean[key] = redact(v)
        return clean

    allowed_error_fields = {"error", "errors", "errorcode", "message", "code", "status",
                            "statuscode", "detail", "reason", "title", "type", "success",
                            "issuccess", "description", "requestid", "traceid", "correlationid"}

    def error_fields(value, depth=0):
        if depth > 5:
            return "[GİZLENDİ]"
        if isinstance(value, dict):
            return {redact(k): error_fields(v, depth+1) for k,v in value.items()
                    if re.sub(r"[^a-z0-9]", "", str(k).lower()) in allowed_error_fields}
        if isinstance(value, list):
            return [error_fields(v, depth+1) for v in value[:10]]
        if isinstance(value, str):
            return redact(value)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return "[GİZLENDİ]"

    headers = {"Key": BIZIMHESAP_DOCUMENTED_KEY, "Token": token, "Accept": "application/json"}
    req = Request(BIZIMHESAP_READ_URLS[kind], method="GET", headers=headers)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": "Streamlit Community Cloud",
        "service": kind,
        "request": {
            "method": "GET", "url": req.full_url,
            "headers": {"Key": BIZIMHESAP_DOCUMENTED_KEY, "Token": "[GİZLENDİ]",
                        "Accept": "application/json"},
            "body": None, "follow_redirects": False,
        },
        "response": {},
        "public_ip": None,
        "public_ip_source": "https://api.ipify.org?format=json",
        "ip_note": "Aynı uygulama sunucusundan ayrı HTTPS isteğiyle ölçülen çıkış IP'sidir. Bizim Hesap isteğinin IP'si farklı olabilir; sunucu IP'leri değişebilir. https://docs.streamlit.io/deploy/streamlit-community-cloud/status",
    }
    try:
        with build_opener(NoRedirect()).open(req, timeout=25) as response:
            report["response"] = {
                "http_status": int(response.status),
                "headers": safe_headers(response.headers),
                "body": "[Kayıt ve kişisel veri paylaşmamak için başarılı yanıt gövdesi eklenmedi.]",
            }
    except HTTPError as exc:
        response = {"http_status": int(exc.code), "headers": safe_headers(exc.headers)}
        try:
            raw = exc.read(16385)
            response["body_truncated"] = len(raw)>16384
            raw = raw[:16384]
            body = raw.decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body)
                response["body"] = error_fields(parsed)
                response["body_note"] = "Yalnızca hata alanları dahil edildi; gizli bilgiler maskelendi."
            except (ValueError, UnicodeError):
                body = re.sub(r"(?is)<(?:script|style)\b[^>]*>.*?</(?:script|style)\s*>", "", body)
                body = unescape(re.sub(r"<[^>]*>", " ", body))
                response["body_text_preview"] = redact(re.sub(r"\s+", " ", body).strip())[:1200]
                response["body_note"] = "JSON olmayan hata gövdesinin maskelenmiş kısa metin önizlemesi."
        except Exception:
            response["body_note"] = "HTTP durum kodu alındı, hata gövdesi okunamadı."
        finally:
            exc.close()
        report["response"] = response
    except (URLError, TimeoutError, OSError) as exc:
        report["response"] = {"http_status": None, "network_error": redact(type(exc).__name__),
                              "message": "Servisten HTTP yanıtı alınamadı."}

    # Ayrı, anahtarsız IP ölçümü. FirmID, Key, ürün veya müşteri bilgisi gönderilmez.
    try:
        ip_req = Request(report["public_ip_source"], headers={"Accept": "application/json"}, method="GET")
        with build_opener(NoRedirect()).open(ip_req, timeout=8) as ip_response:
            raw = ip_response.read(1025)
        if len(raw) > 1024:
            raise ValueError("IP response too large")
        ip = ip_address(json.loads(raw)["ip"])
        if not ip.is_global:
            raise ValueError("Not a public address")
        report["public_ip"] = str(ip)
        report["public_ip_measured_at_utc"] = datetime.now(timezone.utc).isoformat()
    except Exception:
        report["public_ip_error"] = "Çıkış IP'si ölçülemedi; Streamlit'in resmi IP listesi destek ekibine iletilebilir."
    # Final defense: ensure no configured secret appears anywhere in the export.
    # The documented public service Key is intentionally retained, unless it equals a private value.
    safe_report = json.dumps(report, ensure_ascii=False)
    for value in variants:
        if len(value) >= 6:
            safe_report = safe_report.replace(value, "[GİZLENDİ]")
    return json.loads(safe_report)


def bizimhesap_page():
    st.subheader("Bizim Hesap")
    st.info("Sadece okuma testi. Gerçek Bizim Hesap hesabına fatura, sipariş, ürün veya stok kaydı gönderilmez. Merkez stok da değişmez.")
    try:
        bizimhesap_read_token()
    except ValueError as exc:
        st.warning(str(exc))
        return
    st.caption("Bağlantı bilgisi tanımlı. Anahtar ekranda gösterilmez.")
    kind = st.radio("Test edilecek servis", ["products", "warehouses"],
                    format_func=lambda k: {"products": "Ürün listesi", "warehouses": "Depo listesi"}[k],
                    horizontal=True, key="bizimhesap_read_kind")
    if st.button("Bağlantıyı test et", type="primary", key="bizimhesap_read_test"):
        st.session_state.pop("bizimhesap_read_result", None)
        with st.spinner("Bizim Hesap okuma servisi sorgulanıyor..."):
            try:
                count = bizimhesap_read(kind)
                st.session_state["bizimhesap_read_result"] = {
                    "kind": kind, "count": count,
                    "time": datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M:%S"),
                }
            except ValueError as exc:
                st.error(str(exc))
            except Exception:
                st.error("Okuma isteği doğrulanamadı. Hiçbir veri değiştirilmedi.")
    result = st.session_state.get("bizimhesap_read_result")
    if result and result["kind"] == kind:
        st.success("Bizim Hesap okuma bağlantısı başarılı.")
        st.metric("Dönen kayıt sayısı", result["count"])
        st.caption("Son sorgu: " + result["time"] + " · Türkiye saati")
    st.divider()
    st.markdown("### Bizim Hesap destek raporu")
    st.caption("Seçilen okuma isteği tekrar gönderilir. İstek, HTTP yanıtı ve Streamlit sunucusunun çıkış IP bilgisi JSON dosyasına alınır. IP ölçümü ayrı, anahtarsız ipify HTTPS isteğidir. API anahtarları gizlenir; herhangi bir kayıt değiştirilmez.")
    if st.button("Destek raporu oluştur", key="bizimhesap_support_generate"):
        st.session_state.pop("bizimhesap_support_report", None)
        with st.spinner("İstek, yanıt ve çıkış IP bilgisi alınıyor..."):
            try:
                st.session_state["bizimhesap_support_report"] = bizimhesap_support_report(kind)
            except Exception:
                st.error("Destek raporu oluşturulamadı. Hiçbir kayıt değiştirilmedi.")
    report = st.session_state.get("bizimhesap_support_report")
    if report and report.get("service") == kind:
        status = report.get("response", {}).get("http_status")
        st.success("Destek raporu hazır.")
        st.download_button("Destek JSON dosyasını indir",
                           data=json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"),
                           file_name="bizimhesap_destek_"+kind+".json",mime="application/json",
                           key="bizimhesap_support_download_"+kind)
        st.metric("HTTP durum kodu", str(status) if status is not None else "Yanıt yok")
        st.text("Ölçülen public IP: " + str(report.get("public_ip") or "Ölçülemedi"))
        st.caption("Raporu kontrol edip Bizim Hesap desteğine e-posta eki olarak gönder. Başarılı yanıtların ürün kayıtları rapora eklenmez.")
        with st.expander("Raporu görüntüle ve kontrol et"):
            st.json(report)
    st.caption("Fatura gönderme kapalıdır. Fatura taslağı, mevcut cari ve ürün eşleştirmesi ve test ortamı doğrulandıktan sonra ayrıca kurulacaktır.")


# Ortak perakende fiyatı: belirtilen kâr artışını maliyete ekle, kart kesintisini satış
# fiyatı üzerinden telafi et ve küsuratı bir üst tam TL'ye yuvarla.
RETAIL_MARKUP = Decimal("0.40")
RETAIL_POS_RATE = Decimal("0.0361")


def retail_quote(cost_value):
    try:
        cost = profit_decimal(cost_value, "Alış maliyeti", "999999999.999", places=3)
    except ValueError:
        raise ValueError("Geçerli alış maliyeti bulunamadı. Ürün maliyetini kontrol et.") from None
    if cost <= 0:
        raise ValueError("Alış maliyeti sıfır veya tanımsız. Fiyat vermeden önce alış maliyetini gir.")
    base = cost * (Decimal("1") + RETAIL_MARKUP)
    unrounded = base / (Decimal("1") - RETAIL_POS_RATE)
    final = unrounded.to_integral_value(rounding=ROUND_CEILING)
    pos_fee = (final * RETAIL_POS_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {"cost": cost, "base": base, "unrounded": unrounded, "price": final,
            "pos_fee": pos_fee, "remaining": final - pos_fee - cost}


def retail_find_products(rows, query):
    query = str(query or "").strip()
    if not query:
        return []
    code = normalized_barcode(query)
    exact = [r for r in rows if normalized_barcode(r.get("barcode")) == code
             or str(r.get("sku") or "").casefold() == query.casefold()]
    if exact:
        return exact
    if re.fullmatch(r"[0-9]{4}", code):
        return [r for r in rows if normalized_barcode(r.get("barcode")).endswith(code)]
    # Eksik veya yanlış okunan tam sayısal barkod başka ürünü seçmesin.
    if re.fullmatch(r"[0-9]+", code):
        return []
    return find_products(rows, query)


def retail_clear_search():
    st.session_state["retail_barcode"] = ""


def retail_page(rows):
    st.subheader("Perakende Satış")
    st.caption(f"Tek ortak fiyat · KDV dahil alış + %{RETAIL_MARKUP * 100:.0f} kâr artışı · %3,61 POS komisyonu · Üst tam TL")
    stock_camera_input("retail")
    st.button("Yeni ürün okut / aramayı temizle", key="retail_clear", on_click=retail_clear_search)
    query = st.text_input("Barkod okut, son 4 haneyi veya ürün adını yaz", key="retail_barcode",
                          placeholder="Barkod / ürün adı / SKU").strip()
    if not query:
        st.info("Barkod okuyucuyla veya telefon kamerasıyla okut. Ürünün ortak satış fiyatı burada görünecek.")
        return
    matches = retail_find_products(rows, query)
    if not matches:
        st.warning("Ürün bulunamadı. Barkodu kontrol et veya ürün adıyla ara.")
        return
    if len(matches) > 1:
        by_sku = {r["sku"]: r for r in matches}
        st.warning(f"{len(matches)} ürün eşleşti. Fiyatı görmek için doğru ürünü seç.")
        sku = st.selectbox("Ürün seç", ["", *by_sku], key="retail_product_" + query,
                           format_func=lambda k: "Ürün seç" if not k else
                           f"{by_sku[k].get('name') or '—'} | {by_sku[k].get('barcode') or '—'} | {k}")
        item = by_sku.get(sku)
        if not item:
            return
    else:
        item = matches[0]
    st.markdown("#### " + str(item.get("name") or "Ürün"))
    st.caption("Barkod: " + str(item.get("barcode") or "—") + " · SKU: " + str(item.get("sku") or "—"))
    try:
        quote = retail_quote(item.get("cost"))
    except ValueError as exc:
        st.warning(str(exc))
        return
    st.metric("MÜŞTERİYE VERİLECEK FİYAT (KDV DAHİL)", f"{int(quote['price']):,}".replace(",", ".") + " TL")
    a, b = st.columns(2)
    a.metric("Güncel alış maliyeti", purchase_money(quote["cost"], 3))
    try:
        stock = int(item.get("stock") or 0)
    except (ValueError, TypeError, OverflowError):
        stock = 0
    b.metric("Merkez stok", stock)
    if stock <= 0:
        st.warning("Merkez stok tükenmiş görünüyor. Satış yapmadan önce fiziksel stoku kontrol et.")
    with st.expander("Fiyat hesaplama ayrıntıları"):
        st.write(f"Alış + %{RETAIL_MARKUP * 100:.0f}: " + purchase_money(quote["base"]))
        st.write("Yuvarlamadan önce komisyon dahil fiyat: " + purchase_money(quote["unrounded"]))
        st.write("POS komisyonu (%3,61): " + purchase_money(quote["pos_fee"]))
        st.write("Alış ve POS kesintisi sonrası fark: " + purchase_money(quote["remaining"]))
        st.caption("Kâr artışı alış tutarı üzerinden hesaplanır. Fiyat her zaman yukarı tam TL'ye yuvarlanır. Bu fark giderler ve vergiler öncesidir; kesin net kâr değildir.")
    st.caption("Fiyat sorgulama stoku düşürmez, faturaya veya pazaryeri fiyatlarına yazmaz.")


# Finance is separate from any stock or listing operation. GET only, fixed HTTPS host.
HB_FINANCE_URL="https://mpfinance-external.hepsiburada.com/transactions/merchantid/"
HB_FINANCE_MODES={
    "paid":("PaymentDate","Paid","HB tarafından ödenmiş (ödeme tarihi)"),
    "pending":("DueDate","WillBePaid","Bekleyen hakediş (vade tarihi)"),
    "records":("RecordDate",None,"Ayın gelir/gider kayıtları (kayıt tarihi)"),
    "sales":("OrderDate",None,"Satış ayı (sipariş tarihi)"),
}
HB_FINANCE_GROUPS={
    "payment":"Satış tutarı",
    "totalpayment":"Toplu ödeme (ayrı)",
    "campaigndiscount":"Kampanya desteği",
    "campaigndiscountrefund":"Kampanya desteği",
    "paymentservicecostreflection":"Tahsilat yönetim bedeli",
    "paymentservicecostreflectionrefund":"Tahsilat yönetim bedeli",
    "stoppage":"Stopaj",
    "return":"İade",
    "commission":"Komisyon",
    "commissionrefund":"Komisyon",
    "commissioninvoicerefund":"Komisyon",
    "commissioncorrection":"Komisyon",
    "shipmentcostsharingexpense":"Kargo",
    "shipmentcostsharingincome":"Kargo",
    "processingfeeexpense":"Hizmet ve işlem bedeli",
    "processingfeeexpenserefund":"Hizmet ve işlem bedeli",
    "deliveryprocessingfee":"Hizmet ve işlem bedeli",
    "deliveryprocessingfeerefund":"Hizmet ve işlem bedeli",
}


def hb_finance_get(mode,start,end,offset,limit=100):
    if mode not in HB_FINANCE_MODES or type(start) is not date or type(end) is not date or start>end or (end-start).days>30 or start.month!=end.month or start.year!=end.year:
        raise ValueError("Geçerli bir aylık tarih aralığı seç.")
    if type(offset) is not int or not 0<=offset<=10000 or type(limit) is not int or not 1<=limit<=100:
        raise ValueError("Muhasebe sayfalaması geçersiz.")
    merchant,secret,agent=hb_live_config()
    kind,status,_=HB_FINANCE_MODES[mode]
    query={kind+"Start":start.isoformat(),kind+"End":end.isoformat(),"Offset":offset,"Limit":limit}
    if status:
        query["Status"]=status
    auth=base64.b64encode((merchant+":"+secret).encode("utf-8")).decode("ascii")
    req=Request(HB_FINANCE_URL+merchant+"?"+urlencode(query),method="GET",
                headers={"Authorization":"Basic "+auth,"User-Agent":agent,"Accept":"application/json"})
    try:
        with build_opener(NoRedirect()).open(req,timeout=25) as response:
            if response.status!=200:
                raise ValueError("Muhasebe servisi beklenen HTTP 200 yanıtını vermedi.")
            raw=response.read(8*1024*1024+1)
        if len(raw)>8*1024*1024:
            raise ValueError("Muhasebe yanıtı çok büyük.")
        return json.loads(raw,parse_float=Decimal)
    except HTTPError as exc:
        code=int(exc.code); exc.close()
        msg={400:"Tarih veya sorgu biçimi kabul edilmedi.",401:"Muhasebe servisi için kimlik doğrulanamadı; HB desteğinden muhasebe yetkisini kontrol et.",
             403:"Muhasebe servisi okuma yetkisi yok veya henüz aktif değil.",404:"Muhasebe servisi veya kayıt yolu bulunamadı.",
             409:"Para birimi veya muhasebe kayıtları çakışıyor.",429:"Sorgu sınırı aşıldı, biraz bekle."}.get(code,"Muhasebe servisi yanıt vermedi.")
        raise ValueError(f"HTTP {code}: {msg}") from None
    except (URLError,TimeoutError,OSError):
        raise ValueError("Muhasebe servisine ulaşılamadı.") from None
    except (json.JSONDecodeError,UnicodeDecodeError):
        raise ValueError("Muhasebe servisi geçerli JSON döndürmedi.") from None


def hb_finance_extract(payload):
    # Never interpret an unfamiliar response as an empty ledger.
    totals=[]
    obj=payload
    for _ in range(4):
        if isinstance(obj,list):
            if not all(isinstance(v,dict) for v in obj):
                raise ValueError("Muhasebe kayıt biçimi tanınmadı.")
            if totals and len(set(totals))!=1:
                raise ValueError("API toplam kayıt sayısı tutarsız.")
            return obj,totals[0] if totals else None
        if not isinstance(obj,dict):
            break
        m={str(k).casefold():v for k,v in obj.items()}
        if (m.get("success") is False or m.get("issuccess") is False or m.get("error") not in (None,"",False,[],{}) or m.get("errors") not in (None,"",False,[],{})):
            raise ValueError("Muhasebe servisi hata bildirdi.")
        for key in ("totalcount","totalelements","totalrecords","totalitemcount","total"):
            if key in m and m[key] is not None:
                val=m[key]
                if isinstance(val,bool) or not re.fullmatch(r"\d+",str(val)):
                    raise ValueError("API toplam kayıt sayısı geçersiz.")
                totals.append(int(val))
        candidates=[m[k] for k in ("transactions","items","records","results","rows","data","result") if k in m and isinstance(m[k],(list,dict))]
        if len(candidates)!=1:
            break
        obj=candidates[0]
    raise ValueError("Muhasebe API liste biçimi henüz doğrulanamadı. Toplam hesaplanmadı.")


def hb_finance_decimal(value):
    if value is None or isinstance(value,bool):
        raise ValueError("Finans tutarı eksik.")
    try:
        d=Decimal(str(value))
    except (InvalidOperation,ValueError):
        raise ValueError("Finans tutarı geçersiz.") from None
    if not d.is_finite() or abs(d)>Decimal("999999999999.99"):
        raise ValueError("Finans tutarı geçersiz.")
    cents=d.quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)
    if cents!=d:
        raise ValueError("Kuruştan daha hassas finans tutarı geldi; toplama kuralı doğrulanmalı.")
    return cents


def hb_finance_bool(value):
    if type(value) is bool:
        return value
    if isinstance(value,str) and value.strip().casefold() in ("true","false"):
        return value.strip().casefold()=="true"
    raise ValueError("Finans kaydının gelir/gider yönü doğrulanamadı.")


def hb_finance_record(item,mode,start,end):
    m={str(k).casefold():v for k,v in item.items()}
    uid=m.get("id")
    if not isinstance(uid,(str,int)) or isinstance(uid,bool) or not str(uid).strip():
        raise ValueError("Kayıt kimliği eksik; mükerrer kayıt kontrolü yapılamıyor.")
    kind=m.get("transactiontype")
    if not isinstance(kind,str) or not kind.strip():
        raise ValueError("Muhasebe kayıt türü doğrulanamadı.")
    status=m.get("status")
    required=HB_FINANCE_MODES[mode][1]
    if required and (not isinstance(status,str) or status.casefold()!=required.casefold()):
        raise ValueError("Muhasebe kaydının ödeme durumu sorguyla eşleşmiyor.")
    income=hb_finance_bool(m.get("isincome"))
    amount=m.get("amount")
    if isinstance(amount,dict):
        av={str(k).casefold():v for k,v in amount.items()}
        value=hb_finance_decimal(av.get("value"))
        currency=av.get("currencycode",av.get("currency"))
    else:
        value=hb_finance_decimal(amount)
        currency=m.get("currencycode",m.get("currency"))
    if str(currency).strip().upper() not in ("949","TRY","TL"):
        raise ValueError("TRY dışı veya para birimi doğrulanmamış finans kaydı geldi.")
    # Negatif gelir değerini pozitife çevirmek iade/ters kayıtları şişirebilir.
    # Ham eksiyi koru; pozitif gideri eksiye çevir. Çelişen kayıtları ayrıca
    # işaretle: canlı panel toplamıyla teyit edilmeden sonuç sadece önizlemedir.
    key=kind.strip().casefold()
    is_transfer=key=="totalpayment"
    # TotalPayment is the bank settlement entry, not an operating expense.
    # The observed live HB format is income=true and amount<0.
    sign_review=(not income or value>0) if is_transfer else income and value<0
    signed=value if (income or is_transfer) else -abs(value)
    group=HB_FINANCE_GROUPS.get(key)
    if group is None:
        # User can see the original type; unfamiliar types are never discarded.
        if "withholding" in key or "stopaj" in key:
            group="Stopaj (tür adına göre)"
        elif "collection" in key or "tahsilat" in key:
            group="Tahsilat (tür adına göre)"
        else:
            group="Diğer / sınıflandırılmamış"
    field=HB_FINANCE_MODES[mode][0].casefold()
    rawdate=m.get(field)
    if rawdate is not None and str(rawdate).strip():
        try:
            dt=date.fromisoformat(str(rawdate)[:10])
        except ValueError:
            raise ValueError("Kayıt tarihi doğrulanamadı.") from None
        if not start<=dt<=end:
            raise ValueError("API seçilen ay dışından kayıt döndürdü; toplam gösterilmedi.")
    def clean(key):
        v=m.get(key)
        return str(v)[:240] if isinstance(v,(str,int)) and not isinstance(v,bool) else ""
    return {"id":str(uid),"kind":kind[:120],"group":group,"status":clean("status"),
            "amount":signed,"raw_amount":value,"is_income":income,"sign_review":sign_review,"is_transfer":is_transfer,
            "order":clean("ordernumber"),"package":clean("packagenumber"),"sku":clean("sku"),
            "product":clean("productname"),"order_date":clean("orderdate"),"record_date":clean("recorddate"),
            "due_date":clean("duedate"),"payment_date":clean("paymentdate"),"date_missing":not bool(rawdate)}


def hb_finance_fetch(mode,start,end,progress=None,getter=None):
    getter=getter or hb_finance_get
    rows=[]; seen=set(); total_expected=None
    # At most 10,000 records per request mode. Never present a truncated total.
    for offset in range(0,10000,100):
        payload=getter(mode,start,end,offset,100)
        items,total=hb_finance_extract(payload)
        if total is not None:
            if total_expected is not None and total!=total_expected:
                raise ValueError("Sorgu sırasında toplam kayıt sayısı değişti. Tekrar sorgula.")
            total_expected=total
            if total>10000:
                raise ValueError("Ayda 10.000'den fazla kayıt var. Daha dar tarih aralığı gerekir; eksik toplam gösterilmedi.")
        if len(items)>100:
            raise ValueError("API sayfa limitiyle uyumsuz kayıt döndürdü.")
        for item in items:
            record=hb_finance_record(item,mode,start,end)
            if record["id"] in seen:
                raise ValueError("Tekrarlanan finans kaydı algılandı. Çift sayım önlendi.")
            seen.add(record["id"]); rows.append(record)
        if progress:
            progress(len(rows),total_expected)
        if total_expected is not None:
            if len(rows)>total_expected:
                raise ValueError("API liste ve toplam bilgisi çelişiyor.")
            if len(rows)==total_expected:
                return rows
            if len(items)<100:
                raise ValueError("API kayıt listesini eksik döndürdü. Toplam gösterilmedi.")
        elif len(items)<100:
            return rows
    raise ValueError("Sayfalama tamamlanamadı; eksik finans toplamı gösterilmedi.")


def hb_finance_totals(rows):
    # Bank settlements discharge the balance but are not sales or expenses.
    rows=[r for r in rows if not r.get("is_transfer")]
    income=sum((r["amount"] for r in rows if r["amount"]>0),Decimal(0))
    expense=-sum((r["amount"] for r in rows if r["amount"]<0),Decimal(0))
    groups={}
    types={}
    for r in rows:
        groups[r["group"]]=groups.get(r["group"],Decimal(0))+r["amount"]
        k=(r["group"],r["kind"])
        types[k]=types.get(k,Decimal(0))+r["amount"]
    return income,expense,income-expense,groups,types



def hb_finance_transfers(rows):
    items=[r for r in rows if r.get("is_transfer")]
    payout=-sum((r["raw_amount"] for r in items),Decimal(0))
    return items,payout


# Order-month and due-date views are separate from payment-date accounting.
def hb_finance_week_end(d):
    # The merchant's provided payment calendar uses Wednesday–Tuesday periods.
    return d+timedelta(days=(1-d.weekday())%7)


def hb_finance_date_value(v):
    try:
        d=date.fromisoformat(str(v)[:10])
        return d if d.year>=2000 else None
    except (ValueError,TypeError):
        return None


def hb_finance_month_ranges(start,end):
    current=start
    while current<=end:
        following=date(current.year+1,1,1) if current.month==12 else date(current.year,current.month+1,1)
        last=min(end,following-timedelta(days=1))
        yield current,last
        current=last+timedelta(days=1)


def hb_finance_fetch_window(mode,start,end,progress=None,getter=None):
    rows=[]; seen=set()
    for first,last in hb_finance_month_ranges(start,end):
        def update(count,total,base=len(rows)):
            if progress:
                progress(base+count,first,last)
        part=hb_finance_fetch(mode,first,last,update,getter=getter)
        for r in part:
            if r["id"] in seen:
                raise ValueError("Farklı tarih aralıklarında aynı finans kaydı geldi. Çift sayım önlendi; toplam gösterilmedi.")
            seen.add(r["id"]);rows.append(r)
    return rows


def hb_finance_due_groups(rows,weekly=False):
    result={}
    unassigned=Decimal(0);count_unknown=0
    for r in rows:
        if r.get("is_transfer"):
            continue
        due=hb_finance_date_value(r.get("due_date"))
        if due is None:
            unassigned+=r["amount"];count_unknown+=1;continue
        key=hb_finance_week_end(due) if weekly else due
        count,amount=result.get(key,(0,Decimal(0)))
        result[key]=(count+1,amount+r["amount"])
    return result,unassigned,count_unknown


def hb_finance_order_scope(rows):
    linked=[];unlinked=[]
    for r in rows:
        if r.get("is_transfer"):
            continue
        (linked if r.get("order") else unlinked).append(r)
    return linked,unlinked


def hb_finance_sales_page():
    st.markdown("#### Satış ayı net hakedişi")
    st.caption("Siparişin verildiği ay esas alınır; ödeme sonraki ayda yapılmış olsa da satış bu ayda kalır.")
    today=datetime.now(timezone(timedelta(hours=3))).date()
    a,b=st.columns(2)
    year=a.selectbox("Satış yılı",list(range(today.year,max(today.year-6,2017),-1)),key="hb_sales_year")
    months=["Ocak","Şubat","Mart","Nisan","Mayıs","Haziran","Temmuz","Ağustos","Eylül","Ekim","Kasım","Aralık"]
    month=b.selectbox("Satış ayı",list(range(1,13)),index=today.month-1,format_func=lambda m:months[m-1],key="hb_sales_month")
    start=date(year,month,1)
    if start>today:
        st.info("Bu satış ayı henüz başlamadı.");return
    next_month=date(year+1,1,1) if month==12 else date(year,month+1,1)
    last=next_month-timedelta(days=1)
    scope=(year,month)
    state=st.session_state.get("hb_sales_report_v1")
    if st.button("Satış ayının kayıtlarını getir",key="hb_sales_fetch",type="primary"):
        st.session_state.pop("hb_sales_report_v1",None);state=None
        progress=st.empty()
        try:
            rows=hb_finance_fetch("sales",start,last,lambda count,total:progress.caption(f"{count} finans kaydı alındı"+(f" / {total}" if total is not None else "")))
            state={"scope":scope,"rows":rows,"time":datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M")}
            st.session_state["hb_sales_report_v1"]=state
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Satış ayı finans sorgusu tamamlanamadı. Eksik toplam gösterilmedi.")
        finally:
            progress.empty()
    if not state or state.get("scope")!=scope:
        st.info("Ayı seçip sipariş tarihine bağlı finans kayıtlarını getir.");return
    st.caption(f"Son sorgu: {state['time']} · Türkiye saati")
    linked,unlinked=hb_finance_order_scope(state["rows"])
    if not linked:
        st.info("Bu ay için sipariş numarasıyla ilişkilendirilebilen finans kaydı bulunamadı.")
        if unlinked:
            st.caption(f"{len(unlinked)} siparişe bağlanamayan kayıt ayrı tutuldu; satış netine dahil edilmedi.")
        return
    income,expense,net,groups,types=hb_finance_totals(linked)
    unusual=[r for r in linked if r.get("sign_review")]
    a,b=st.columns(2)
    a.metric("Satış ve diğer gelirler",purchase_money(income))
    b.metric("HB kesintileri",purchase_money(expense))
    st.metric("HB masrafları sonrası net hakediş"+(" (önizleme)" if unusual else ""),purchase_money(net))
    st.caption(f"{len({r['order'] for r in linked})} sipariş. Ürün alış maliyeti, vergiler ve HB dışındaki giderler henüz düşülmedi.")
    if unusual:
        st.warning("Bazı satış/kesinti hareketlerinde alışılmadık tutar işareti var. Neti panelle karşılaştır.")
    if unlinked:
        _,_,unlinked_net,_,_=hb_finance_totals(unlinked)
        st.warning(f"{len(unlinked)} sipariş numarasına bağlanamayan kaydın neti {purchase_money(unlinked_net)}. Bir satış ayına güvenle atanamadığından yukarıdaki nete dahil edilmedi.")
    with st.expander("Satış ve kesinti ayrıntıları"):
        gdf=pd.DataFrame([{"Kalem":k,"Net (TL)":float(v)} for k,v in sorted(groups.items())])
        if not gdf.empty:
            st.dataframe(gdf,hide_index=True,use_container_width=True,column_config={"Net (TL)":st.column_config.NumberColumn(format="%.2f TL")})
    paid=[r for r in linked if r["status"].casefold()=="paid"]
    pending=[r for r in linked if r["status"].casefold()=="willbepaid"]
    other=[r for r in linked if r["status"].casefold() not in ("paid","willbepaid")]
    st.markdown("#### Bu ayın siparişlerinin ödeme durumu")
    a,b=st.columns(2)
    a.metric("Ödenmiş kayıt neti",purchase_money(hb_finance_totals(paid)[2]))
    b.metric("Ödeme bekleyen net",purchase_money(hb_finance_totals(pending)[2]))
    if other:
        st.caption("Diğer ödeme durumları neti: "+purchase_money(hb_finance_totals(other)[2]))
    st.caption("Bu satış ayına ait kayıtların durumudur; banka ödemesi değildir. Mağaza vadesi: 24 iş günü (bildirdiğin süre).")
    due,unassigned,missing=hb_finance_due_groups(pending)
    if due:
        st.markdown("#### Bu ayın satışlarından kalan vadeler")
        st.dataframe(pd.DataFrame([{"HB vade tarihi":d.strftime("%d.%m.%Y"),"Tahmini ödeme günü":hb_finance_week_end(d).strftime("%d.%m.%Y"),"Bekleyen net (TL)":float(v[1])} for d,v in sorted(due.items())]),hide_index=True,use_container_width=True)
        st.caption("Vade tarihi HB kaydıdır. Salı günü, gönderdiğin HB ödeme takviminin Çarşamba–Salı aralıklarına göre tahmini gruplamadır; kesin transfer günü değildir.")
    if missing:
        st.warning(f"{missing} bekleyen kaydın vade tarihi dönmedi; bunların neti {purchase_money(unassigned)}. Ödeme tarihi tahmin edilmedi.")
    if any(r.get("date_missing") for r in linked):
        st.caption("Bazı satırların sipariş tarihi alanı boş; API'nin sipariş tarihi filtresi ve sipariş numarası esas alındı.")
    with st.expander("Sipariş bazında hakediş"):
        per_order={}
        for r in linked:
            per_order.setdefault(r["order"],[]).append(r)
        display=[]
        for order,items in per_order.items():
            inc,exp,n,_,_=hb_finance_totals(items)
            due_days=sorted({d for d in (hb_finance_date_value(r.get("due_date")) for r in items if r["status"].casefold()=="willbepaid") if d})
            display.append({"Sipariş":order,"Sipariş tarihi":next((r["order_date"][:10] for r in items if r["order_date"]),""),"Gelir (TL)":float(inc),"Kesinti (TL)":float(exp),"HB neti (TL)":float(n),"Bekleyen vade":", ".join(d.strftime("%d.%m.%Y") for d in due_days)})
        st.dataframe(pd.DataFrame(display),hide_index=True,use_container_width=True)
    st.info("Muhasebe kayıtları teslimattan sonra oluşur. Henüz teslim edilmemiş, kayda geçmemiş veya siparişe bağlanamayan masraflar bu satış netinde olmayabilir; açık ay daha sonra değişebilir.")


def hb_finance_future_page():
    st.markdown("#### Gelecek tahmini ödemeler")
    st.caption("HB'de henüz ödenmedi durumundaki finans kayıtları gerçek vade tarihine göre haftalık gruplanır.")
    today=datetime.now(timezone(timedelta(hours=3))).date()
    weeks=st.selectbox("İzlenecek hafta sayısı",[5,8,12],index=0,key="hb_future_weeks")
    first_pay=hb_finance_week_end(today)
    start=first_pay-timedelta(days=6)
    end=first_pay+timedelta(weeks=weeks-1)
    scope=(start,end)
    st.caption(f"Vade aralığı: {start:%d.%m.%Y} – {end:%d.%m.%Y}. Mağaza vadesi bilgisi: 24 iş günü (kullanıcı beyanı); ödeme tahminine HB kayıtlarındaki tarih esas alınır.")
    state=st.session_state.get("hb_future_report_v1")
    if st.button("Gelecek ödemeleri getir",key="hb_future_fetch",type="primary"):
        st.session_state.pop("hb_future_report_v1",None);state=None
        progress=st.empty()
        try:
            rows=hb_finance_fetch_window("pending",start,end,lambda count,a,b:progress.caption(f"{count} kayıt · {a:%d.%m} – {b:%d.%m}"))
            state={"scope":scope,"rows":rows,"time":datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M")}
            st.session_state["hb_future_report_v1"]=state
        except ValueError as exc:
            st.error(str(exc))
        except Exception:
            st.error("Gelecek ödeme sorgusu tamamlanamadı. Eksik toplam gösterilmedi.")
        finally:
            progress.empty()
    if not state or state.get("scope")!=scope:
        st.info("Gelecek ödemeleri getir butonuna bas.");return
    rows=state["rows"]
    dated,missing_net,missing=hb_finance_due_groups(rows,weekly=True)
    unusual=[r for r in rows if r.get("sign_review")]
    extras=[r for r in rows if r.get("is_transfer")]
    total=sum((a for _,a in dated.values()),Decimal(0))
    st.caption(f"Son sorgu: {state['time']} · Türkiye saati")
    st.metric("Tarihi belli toplam tahmini alacak"+(" (önizleme)" if unusual else ""),purchase_money(total))
    weekdays=[]
    for i in range(weeks):
        pay=first_pay+timedelta(weeks=i)
        n,amount=dated.get(pay,(0,Decimal(0)))
        weekdays.append({"Tahmini ödeme günü":pay.strftime("%d.%m.%Y")+" Salı","Hakediş dönemi":(pay-timedelta(days=6)).strftime("%d.%m.%Y")+" – "+pay.strftime("%d.%m.%Y"),"Tahmini tutar (TL)":float(amount)})
    st.dataframe(pd.DataFrame(weekdays),hide_index=True,use_container_width=True,column_config={"Tahmini tutar (TL)":st.column_config.NumberColumn(format="%.2f TL")})
    if missing:
        st.warning(f"{missing} kaydın gerçek vade tarihi eksik. Bu kayıtların {purchase_money(missing_net)} neti haftalara paylaştırılmadı.")
    if extras:
        st.caption(f"{len(extras)} toplu ödeme satırı tekrar alacak sayılmadı.")
    if unusual:
        st.warning("Alışılmadık işaretli kayıtlar var; tutarları HB ödeme takvimiyle doğrula.")
    st.caption("Salı tarihleri gönderdiğin HB ödeme ekranındaki haftalık dönem mantığıyla tahmin edilmiştir. Tatil, iade, teslim edilmeyen siparişler, yeni kesintiler, önceki dönemden devreden bakiyeler ve HB ödeme kuralları nedeniyle banka ödeme tutarı veya günü değişebilir. Bu ekran kesin ödeme garantisi değildir.")
    with st.expander("Vade tarihine göre ayrı kayıtlar"):
        direct,_,_=hb_finance_due_groups(rows)
        st.dataframe(pd.DataFrame([{"HB vadesi":d.strftime("%d.%m.%Y"),"Kayıt":v[0],"Net (TL)":float(v[1])} for d,v in sorted(direct.items())]),hide_index=True,use_container_width=True)


def hb_finance_page():
    st.subheader("Hepsiburada Aylık Finans")
    st.caption("Salt okunur muhasebe sorgusu. Veritabanı, stok, sipariş, fiyat ve banka hesabına hiçbir işlem yapılmaz.")
    try:
        hb_live_config()
    except ValueError as exc:
        st.warning(str(exc)); return
    section=st.radio("Finans görünümü",["Aylık finans özeti","Satış ayı kazancı ve vade","Gelecek ödemeler"],horizontal=True,key="hb_fin_section")
    if section=="Satış ayı kazancı ve vade":
        hb_finance_sales_page();return
    if section=="Gelecek ödemeler":
        hb_finance_future_page();return
    today=datetime.now(timezone(timedelta(hours=3))).date()
    a,b=st.columns(2)
    year=a.selectbox("Yıl",list(range(today.year,max(today.year-6,2017),-1)),key="hb_fin_year")
    months=["Ocak","Şubat","Mart","Nisan","Mayıs","Haziran","Temmuz","Ağustos","Eylül","Ekim","Kasım","Aralık"]
    month=b.selectbox("Ay",list(range(1,13)),index=today.month-1,format_func=lambda m:months[m-1],key="hb_fin_month")
    start=date(year,month,1)
    if start>today:
        st.info("Henüz başlamamış ayı seçtin.");return
    next_month=date(year+1,1,1) if month==12 else date(year,month+1,1)
    last=next_month-timedelta(days=1)
    scope=(year,month)
    # Only this session; no database or persistent financial cache.
    state=st.session_state.get("hb_fin_report_v2")
    if st.button("Aylık finans kayıtlarını getir",key="hb_fin_fetch",type="primary"):
        st.session_state.pop("hb_fin_report_v2",None)
        data={}; errors={}
        progress=st.empty()
        for mode in ("paid","pending","records"):
            _,_,label=HB_FINANCE_MODES[mode]
            def update(count,total,label=label):
                progress.caption(f"{label}: {count} kayıt"+(f" / {total}" if total is not None else ""))
            try:
                data[mode]=hb_finance_fetch(mode,start,last,update)
            except ValueError as exc:
                errors[mode]=str(exc)
            except Exception:
                errors[mode]="Muhasebe yanıtı işlenemedi. Kayıt toplamı gösterilmedi."
        progress.empty()
        state={"scope":scope,"data":data,"errors":errors,"time":datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M")}
        st.session_state["hb_fin_report_v2"]=state
    if not state or state.get("scope")!=scope:
        st.info("Ayı seç ve finans kayıtlarını getir. Sonuçlar birbirinden bağımsız üç tarih filtresiyle okunur.")
        return
    st.caption(f"Son sorgu: {state['time']} · Türkiye saati. Ödenen ve bekleyen toplamları farklı tarih türlerine dayanır; birbiriyle toplanmaz.")
    summary=st.columns(3)
    for box,mode,label in zip(summary,("paid","pending","records"),("HB toplu ödeme kayıtları","Vadesi bu ay olan bekleyen net","Ayın satış ve kesinti neti")):
        if mode in state["data"]:
            records=state["data"][mode]
            _,_,net,_,_=hb_finance_totals(records)
            transfers,payout=hb_finance_transfers(records)
            conflicts=sum(bool(r.get("sign_review")) for r in records)
            if mode=="paid":
                if transfers:
                    box.metric(label+(" (önizleme)" if any(r.get("sign_review") for r in transfers) else ""),purchase_money(payout))
                    box.caption(f"{len(transfers)} toplu ödeme kaydı")
                elif records:
                    box.metric(label,"Kayıt bulunamadı")
                    box.caption("Ödenmiş satış kayıtları var, ancak TotalPayment yok.")
                else:
                    box.metric(label,purchase_money(Decimal(0)))
                    box.caption("Ödenmiş kayıt yok.")
            else:
                box.metric(label+(" (önizleme)" if conflicts else ""),purchase_money(net))
                box.caption(f"{len(records)-len(transfers)} satış/kesinti kaydı"+(f" · {conflicts} işaret kontrolü" if conflicts else ""))
        else:
            box.metric(label,"Doğrulanamadı")
            box.caption(state["errors"].get(mode,"Veri alınamadı."))
    st.info("Toplu ödeme tutarı HB'nin TotalPayment kayıtlarından gelir. Bankaya fiilen geçiş banka ekstresiyle doğrulanır. Bekleyen net yalnız seçilen ayda vadesi olan kayıtları kapsar. Satış/kesinti neti, kayıt tarihine göre hesaplanır; bu üç rakam toplanmaz.")
    show_mode=st.radio("İncelenecek hareketler",["paid","pending","records"],format_func=lambda m:HB_FINANCE_MODES[m][2],horizontal=True,key="hb_fin_view")
    if show_mode not in state["data"]:
        st.warning(state["errors"].get(show_mode,"Veri alınamadı.")); return
    records=state["data"][show_mode]
    if not records:
        st.info("Bu sorguda kayıt yok."); return
    income,expense,net,groups,types=hb_finance_totals(records)
    transfers,payout=hb_finance_transfers(records)
    operations=[r for r in records if not r.get("is_transfer")]
    unusual=[r for r in records if r.get("sign_review")]
    if unusual:
        st.warning(f"{len(unusual)} alışılmadık işaretli kayıt var. Ham tutarlar korunmuştur; net sonuç panelle karşılaştırılmalıdır.")
        with st.expander("Tutar yönü kontrolü",expanded=False):
            st.dataframe(pd.DataFrame([{"API türü":r["kind"],"API yönü":"Gelir" if r["is_income"] else "Gider","Ham tutar (TL)":float(r["raw_amount"]),"Toplu ödeme":r["is_transfer"]} for r in unusual]),hide_index=True,use_container_width=True)
    if transfers:
        st.markdown("#### Toplu ödeme listesi")
        st.metric("Toplu ödeme kayıt toplamı"+(" (önizleme)" if any(r.get("sign_review") for r in transfers) else ""),purchase_money(payout))
        st.dataframe(pd.DataFrame([{"Ödeme tarihi":r["payment_date"],"Kayıt tarihi":r["record_date"],"Ödeme kaydı":r["id"],"HB ödeme tutarı (TL)":float(-r["raw_amount"]),"Durum":r["status"]} for r in transfers]),hide_index=True,use_container_width=True)
        if show_mode=="paid":
            st.caption("Transfer hariç ödenmiş satış/kesinti neti: "+purchase_money(net)+" · Toplu ödeme farkı (net − ödeme): "+purchase_money(net-payout)+". Farkın nedeni ayrıca mutabakat gerektirir.")
        st.caption("Bu ödeme kayıtları aşağıdaki satış ve kesinti toplamlarına ikinci kez eklenmez.")
    st.markdown("#### Satış ve kesinti özeti (toplu ödemeler hariç)")
    a,b,c=st.columns(3)
    a.metric("Toplam gelir kayıtları",purchase_money(income))
    b.metric("Toplam gider kayıtları",purchase_money(expense))
    c.metric("Satış - kesinti neti"+(" (önizleme)" if unusual else ""),purchase_money(net))
    gdf=pd.DataFrame([{"Kalem":k,"Net (TL)":float(v)} for k,v in sorted(groups.items())])
    if not gdf.empty:
        st.dataframe(gdf,hide_index=True,use_container_width=True,column_config={"Net (TL)":st.column_config.NumberColumn(format="%.2f TL")})
    if "Diğer / sınıflandırılmamış" in groups:
        st.caption("Tanımlanmamış satış/kesinti kayıtları net tutara dahil edilmiştir ve gerçek API tür adıyla ayrıntıda görünür.")
    if any(r["date_missing"] for r in records):
        st.caption("Bazı kayıtlarda filtreye esas tarih ayrıca dönmedi; resmi API tarih filtresi esas alındı.")
    with st.expander("Kesinti türlerinin ayrıntısı"):
        st.dataframe(pd.DataFrame([{"Kalem":k[0],"API kayıt türü":k[1],"Net (TL)":float(v)} for k,v in sorted(types.items())]),hide_index=True,use_container_width=True)
    with st.expander("Finans kayıtları"):
        q=st.text_input("Sipariş no, paket no, ürün veya SKU ara",key="hb_fin_search").casefold().strip()
        visible=records if not q else [r for r in records if any(q in str(r[k]).casefold() for k in ("order","package","sku","product","kind"))]
        display=[{"Sipariş":r["order"],"Paket":r["package"],"HB SKU":r["sku"],"Ürün":r["product"],
                  "Kayıt türü":r["kind"],"Durum":r["status"],"Kayıt tarihi":r["record_date"],"Vade":r["due_date"],"Ödeme tarihi":r["payment_date"],"API yönü":"Gelir" if r.get("is_income") else "Gider",
                  "API ham tutar (TL)":float(r.get("raw_amount",r["amount"])),
                  "Toplu ödeme kaydı":r["is_transfer"],
                  "Satış/kesinti etkisi (TL)":float(r["amount"]) if not r["is_transfer"] else 0.0,
                  "Toplu ödeme (TL)":float(-r["raw_amount"]) if r["is_transfer"] else 0.0} for r in visible]
        st.caption(f"{len(visible)} kayıt (üstteki toplamlar arama filtresinden etkilenmez).")
        st.dataframe(pd.DataFrame(display),hide_index=True,use_container_width=True)
        if display:
            export=pd.DataFrame(display)
            # Prevent formula interpretation in spreadsheet apps for remote text.
            for col in export.select_dtypes(include=["object","string"]).columns:
                export[col]=export[col].map(lambda x:"'"+x if isinstance(x,str) and x.lstrip().startswith(("=","+","-","@")) else x)
            st.download_button("Bu kayıtları CSV indir",export.to_csv(index=False).encode("utf-8-sig"),
                               f"hb_finans_{year}_{month:02d}_{show_mode}.csv","text/csv")
    st.caption("Aylık ürün kârı henüz hesaplanmıyor. Gerçek satılan ürün miktarı, iade, barkod eşleşmesi ve satış tarihindeki alış maliyeti doğrulandıktan sonra eklenecek.")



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
    st.info("Trendyol ve Hepsiburada genel canlı ekranları salt okunur. Hepsiburada tek ürün denemesi yalnız açık onayla yapılır. Otomatik stok eşitleme kapalıdır.")
    if "notice" in st.session_state:
        st.success(st.session_state.pop("notice"))
    page = st.radio("Menü", ["Genel Bakış", "Ürünler", "Ürün Yönetimi", "Fiyat Yönetimi", "Perakende Satış", "Kâr Hesaplama",
                            "Stok Yönetimi", "Stok Hareketleri", "Saha Siparişleri", "Mal Alımı", "Excel Aktarımı", "Depo Sayımı", "Siparişler", "Trendyol", "Hepsiburada Canlı", "HB Aylık Finans", "Hepsiburada Test", "Bizim Hesap"], horizontal=True, label_visibility="collapsed")
    actor=st.sidebar.selectbox("İşlem yapan kişi",["","zuhal","murat"],
                               format_func=lambda k:STOCK_ACTORS.get(k,"Kişi seç"),
                               key="koza_stock_actor")
    st.sidebar.caption("Stok işlemleri seçilen kişiyle kayıt altına alınır.")
    if page in STOCK_WRITE_PAGES:
        if not actor:
            st.warning("Stokla ilgili işlemlere devam etmek için soldan işlem yapan kişiyi seç.")
            return
        try:
            sb=stock_audit_client(actor,STOCK_WRITE_PAGES[page])
        except Exception as exc:
            code=re.sub(r"[^A-Za-z0-9_-]","",str(getattr(exc,"code","") or type(exc).__name__))[:40]
            st.error(f"İşlem yapan kişi doğrulanamadı. Stok değişikliği yapılmadı. Kontrol kodu: {code}")
            return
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
        visible_skus = set(found["sku"].tolist())
        selected = pick_product([r for r in rows if r["sku"] in visible_skus], "detail_product")
        if selected:
            st.caption(f"SKU: {selected['sku']} | Barkod: {selected['barcode']}")
            st.write(f"**{selected['name']}**")
            st.write(f"Marka: {text(selected.get('brand')) or '—'} · Kategori: {text(selected.get('category')) or '—'}")
            st.write(f"Merkez stok: {selected.get('stock', 0)} · Minimum stok: {selected.get('min_stock', 2)}")
            product_purchase_history(sb, selected)
            product_stock_movements(sb, selected)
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
                values = {k: st.text_input(f"{v} satış fiyatı (KDV dahil TL)", value=format_number(item.get(k)))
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

    elif page == "Perakende Satış":
        retail_page(rows)

    elif page == "Kâr Hesaplama":
        profit_page(rows)

    elif page == "Stok Yönetimi":
        st.caption("Faturalı stok girişi ve maliyet güncellemesi için Mal Alımı bölümünü kullan. Buradaki stok işlemleri alış maliyetini değiştirmez.")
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
                            movement_source={"Stok girişi":"manual_in","Stok çıkışı":"manual_out","Stok düzeltme":"manual_adjust"}[operation]
                            try:
                                movement_client=stock_audit_client(actor,movement_source)
                            except Exception as exc:
                                code=re.sub(r"[^A-Za-z0-9_-]","",str(getattr(exc,"code","") or type(exc).__name__))[:40]
                                st.error(f"İşlem yapan kişi doğrulanamadı; stok değiştirilmedi. Kontrol kodu: {code}")
                                return
                            save_change(movement_client, item, {"stock": target}, f"Stok güncellendi: {current} → {target} adet.")
                        except ValueError as exc:
                            st.error(str(exc))

    elif page == "Stok Hareketleri":
        stock_movements_page(sb, rows)

    elif page == "Saha Siparişleri":
        field_orders_page(sb, rows, actor)

    elif page == "Mal Alımı":
        purchase_page(sb, rows)

    elif page == "Depo Sayımı":
        count_v2_page(sb, rows)

    elif page == "Siparişler":
        combined_orders_page(rows)

    elif page == "Trendyol":
        trendyol_page(rows)

    elif page == "Hepsiburada Canlı":
        hepsiburada_live_page(rows)

    elif page == "HB Aylık Finans":
        hb_finance_page()

    elif page == "Hepsiburada Test":
        hepsiburada_test_page()

    elif page == "Bizim Hesap":
        bizimhesap_page()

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
