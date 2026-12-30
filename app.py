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
    key="simple_profit_"+sku+"_"+channel
    st.markdown("#### Masraflar")
    st.caption("KDV dahil tutarlar. Giderleri siparişin tamamı için gir.")
    a,b=st.columns(2)
    commission_mode=a.radio("Komisyon biçimi",["Yüzde (%)","Tutar (TL)"],horizontal=True,key=key+"_comm_mode")
    commission_text=b.text_input("Komisyon (%)" if commission_mode=="Yüzde (%)" else "Komisyon tutarı (TL)",
                                placeholder="Örnek: 19",key=key+"_comm_"+commission_mode)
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
        shipping_vat_text=a.text_input("Kargo KDV (%)",value="20",key=key+"_shipping_vat")
        platform_vat_text=b.text_input("Platform KDV (%)",value="20",key=key+"_platform_vat")
        invoice_vat_text=c.text_input("Fatura KDV (%)",value="20",key=key+"_invoice_vat")
        a,b=st.columns(2)
        packing_vat_text=a.text_input("Paketleme KDV (%)",value="20",key=key+"_packing_vat")
        other_vat_text=b.text_input("Diğer gider KDV (%)",value="20",key=key+"_other_vat")
    common=None
    if not text(commission_text) or not text(shipping_text):
        st.info("Komisyon ve kargo tutarını gir. Gider yoksa 0 yaz.")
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
            expenses=[
                ("Kargo",profit_decimal(shipping_text,"Kargo"),profit_decimal(shipping_vat_text,"Kargo KDV","100")),
                ("Platform hizmet bedeli",profit_decimal(platform_text,"Platform hizmet bedeli"),profit_decimal(platform_vat_text,"Platform KDV","100")),
                ("Fatura kesim bedeli",profit_decimal(invoice_text,"Fatura kesim bedeli"),profit_decimal(invoice_vat_text,"Fatura KDV","100")),
                ("Paketleme",profit_decimal(packing_text,"Paketleme"),profit_decimal(packing_vat_text,"Paketleme KDV","100")),
                ("Diğer giderler",profit_decimal(other_text,"Diğer giderler"),profit_decimal(other_vat_text,"Diğer KDV","100"))
            ]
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
                suggested=simple_profit_target(cost,*common,goal_unit=target if is_amount else None,goal_margin=None if is_amount else target)
                if suggested is None:
                    st.warning("Bu giderlerle seçilen hedef için geçerli satış fiyatı bulunamadı.")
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
    st.caption("Tüm işlemler yalnız SIT test ortamında çalışır. Canlı entegrasyon henüz kapalıdır.")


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
    st.info("Trendyol sipariş bağlantıları yalnızca okuma modunda. Otomatik stok eşitleme kapalı; değişiklikler merkezi veritabanına kaydedilir.")
    if "notice" in st.session_state:
        st.success(st.session_state.pop("notice"))
    page = st.radio("Menü", ["Genel Bakış", "Ürünler", "Ürün Yönetimi", "Fiyat Yönetimi", "Perakende Satış", "Kâr Hesaplama",
                            "Stok Yönetimi", "Stok Hareketleri", "Saha Siparişleri", "Mal Alımı", "Excel Aktarımı", "Depo Sayımı", "Siparişler", "Trendyol", "Hepsiburada Test", "Bizim Hesap"], horizontal=True, label_visibility="collapsed")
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
