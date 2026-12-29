import streamlit as st
import pandas as pd
from datetime import datetime, timezone
from supabase import create_client

st.set_page_config(page_title="Koza Dükkan Stok Paneli", page_icon="📦", layout="wide")

CHANNELS = [
    "Trendyol",
    "Hepsiburada",
    "N11",
    "Amazon",
    "PTT AVM",
    "Pazarama",
    "Ecza1",
    "Farmazon",
    "ÇiçekSepeti",
    "Shopier"

@st.cache_resource
def get_supabase():
    return create_client(
        st.secrets["SUPABASE_URL"],
        st.secrets["SUPABASE_SECRET_KEY"]
    )

def get_df(sb):
    rows = sb.table("products").select("*").order("name").execute().data
    columns = {
        "sku": "İç SKU",
        "barcode": "Barkod",
        "name": "Ürün Adı",
        "variant": "Varyant",
        "brand": "Marka",
        "category": "Kategori",
        "stock": "Merkez Stok",
        "cost": "Alış Fiyatı",
        "vat": "KDV (%)",
        "trendyol": "Trendyol Fiyatı",
        "hepsiburada": "Hepsiburada Fiyatı",
        "n11": "N11 Fiyatı",
        "amazon": "Amazon Fiyatı",
        "pttavm": "PTT AVM Fiyatı",
"pazarama": "Pazarama Fiyatı",
"ecza1": "Ecza1 Fiyatı",
"farmazon": "Farmazon Fiyatı",
"ciceksepeti": "ÇiçekSepeti Fiyatı",
"shopier": "Shopier Fiyatı",
        "min_stock": "Minimum Stok",
        "description": "Açıklama"
    }
    return pd.DataFrame(rows)

def import_excel(file, sb):
    df = pd.read_excel(file, sheet_name="Program_Yukleme", dtype=str)
    df.columns = df.columns.astype(str).str.replace("\xa0", " ", regex=False).str.strip()

    aliases = {
        "sku": ["İç SKU", "SKU", "Stok Kodu"],
        "barcode": ["Orijinal Barkod / GTIN", "Barkod"],
        "name": ["Ürün Adı", "Ürün adı", "Urun Adi"],
        "variant": ["Renk / Varyant", "Varyant"],
        "brand": ["Marka"],
        "category": ["Kategori"],
        "stock": ["Merkez Stok", "Stok", "Adet", "Depo Stoğu", "Depo Stogu"],
        "cost": ["Alış Fiyatı", "Ürünün alış fiyatı", "Alis Fiyati"],
        "vat": ["KDV (%)", "KDV"],
        "trendyol": ["Trendyol Fiyatı", "Trendyol satış fiyatı", "Trendyol Fiyati"],
        "hepsiburada": ["Hepsiburada Fiyatı", "Hepsiburada satış fiyatı"],
        "n11": ["N11 Fiyatı", "N11 satış fiyatı"],
        "amazon": ["Amazon Fiyatı", "Amazon satış fiyatı"],
        "pttavm": ["PTT AVM Fiyatı", "PTT AVM satış fiyatı"],
"pazarama": ["Pazarama Fiyatı"],
"ecza1": ["Ecza1 Fiyatı"],
"farmazon": ["Farmazon Fiyatı"],
"ciceksepeti": ["ÇiçekSepeti Fiyatı"],
"shopier": ["Shopier Fiyatı"],,
        "min_stock": ["Minimum Stok", "Minimum stok uyarısı"],
        "description": ["Açıklama", "Ürün açıklaması"]
    }

    cols = {
        k: next((x for x in opts if x in df.columns), None)
        for k, opts in aliases.items()
    }

    if not cols["barcode"] or not cols["name"]:
        raise ValueError("Excel dosyasında Barkod ve Ürün Adı sütunları bulunamadı.")

    def val(row, key, default=""):
        col = cols[key]
        if not col or pd.isna(row[col]) or str(row[col]).strip() == "":
            return default
        return str(row[col]).strip()

    def num(value, default=0):
        try:
            return float(str(value).replace(",", "."))
        except:
            return default

    records = []
    for i, row in df.iterrows():
        barcode = val(row, "barcode")
        name = val(row, "name")

        if not barcode or barcode.lower() == "nan" or not name or name.lower() == "nan":
            continue

        record = {
            "sku": val(row, "sku", f"KD-{i+1:04d}"),
            "barcode": barcode,
            "name": name,
            "variant": val(row, "variant"),
            "brand": val(row, "brand"),
            "category": val(row, "category"),
            "stock": int(num(val(row, "stock"), 0)),
            "cost": num(val(row, "cost"), 0),
            "vat": num(val(row, "vat"), 20),
            "trendyol": num(val(row, "trendyol"), 0) if val(row, "trendyol") else None,
            "hepsiburada": num(val(row, "hepsiburada"), 0) if val(row, "hepsiburada") else None,
            "n11": num(val(row, "n11"), 0) if val(row, "n11") else None,
            "amazon": num(val(row, "amazon"), 0) if val(row, "amazon") else None,
            "pttavm": num(val(row, "pttavm"), 0) if val(row, "pttavm") else None,
"pazarama": num(val(row, "pazarama"), 0) if val(row, "pazarama") else None,
"ecza1": num(val(row, "ecza1"), 0) if val(row, "ecza1") else None,
"farmazon": num(val(row, "farmazon"), 0) if val(row, "farmazon") else None,
"ciceksepeti": num(val(row, "ciceksepeti"), 0) if val(row, "ciceksepeti") else None,
"shopier": num(val(row, "shopier"), 0) if val(row, "shopier") else None,
            "min_stock": int(num(val(row, "min_stock"), 2)),
            "description": val(row, "description"),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        records.append(record)

    for start in range(0, len(records), 100):
        sb.table("products").upsert(
            records[start:start+100],
            on_conflict="sku"
        ).execute()

    return len(records)

try:
    sb = get_supabase()
    df = get_df(sb)
except Exception as e:
    st.error("Veritabanına bağlanılamadı. Streamlit Secrets ayarlarını kontrol et.")
    st.exception(e)
    st.stop()

st.title("📦 Koza Dükkan | Stok ve Ürün Paneli")
st.caption("Kalıcı veritabanı bağlantısı • Merkezi stok takibi • Pazaryerlerine ayrı fiyatlar")
st.warning("Bu uygulama henüz pazaryerlerine bağlı değildir. Trendyol ve diğer kanalların siparişlerini otomatik çekme ve stok senkronizasyonu sonraki aşamada kurulacaktır.")

t1, t2, t3 = st.tabs(["Genel Bakış", "Ürünler", "Excel Aktarımı"])

with t1:
    a, b, d = st.columns(3)
    a.metric("Ürün sayısı", len(df))
    b.metric("Toplam merkez stok", int(df["stock"].fillna(0).sum()) if len(df) else 0)
    d.metric("Minimum stok seviyesinde", int((df["stock"].fillna(0) <= df["min_stock"].fillna(2)).sum()) if len(df) else 0)

    if len(df):
        low = df[df["stock"].fillna(0) <= df["min_stock"].fillna(2)]
        st.subheader("Stok uyarıları")
        st.dataframe(
            low[["sku", "barcode", "name", "stock", "min_stock"]],
            use_container_width=True,
            hide_index=True
        )
    else:
        st.info("Henüz ürün aktarılmadı. Excel Aktarımı sekmesinden dosyanı yükleyebilirsin.")

with t2:
    q = st.text_input("Ürün adı, barkod veya SKU ara")
    shown = df
    if q and len(df):
        shown = df[df.astype(str).apply(
            lambda s: s.str.contains(q, case=False, na=False)
        ).any(axis=1)]

        st.dataframe(
        shown.drop(columns=["updated_at"], errors="ignore").rename(columns={
            "sku": "Ürün Kodu",
            "barcode": "Barkod",
            "name": "Ürün Adı",
            "variant": "Varyant",
            "brand": "Marka",
            "category": "Kategori",
            "stock": "Merkez Stok",
            "cost": "Alış Fiyatı",
            "vat": "KDV (%)",
            "trendyol": "Trendyol Fiyatı",
            "hepsiburada": "Hepsiburada Fiyatı",
            "n11": "N11 Fiyatı",
            "amazon": "Amazon Fiyatı",
            "pttavm": "PTT AVM Fiyatı",
            "pazarama": "Pazarama Fiyatı",
            "ecza1": "Ecza1 Fiyatı",
            "farmazon": "Farmazon Fiyatı",
            "ciceksepeti": "ÇiçekSepeti Fiyatı",
            "shopier": "Shopier Fiyatı",
            "min_stock": "Minimum Stok",
            "description": "Açıklama"
        }),
        use_container_width=True,
        hide_index=True
    )

    st.download_button(
        "Ürün listesini CSV indir",
        df.to_csv(index=False).encode("utf-8-sig"),
        "koza_urun_listesi.csv",
        "text/csv"
    )

    st.divider()
    st.subheader("Merkez stok düzeltme")

    if len(df):
        sku = st.selectbox("Ürün seç", df["sku"].tolist())
        item = df[df["sku"] == sku].iloc[0]

        with st.form("stock_form"):
            qty = st.number_input(
                "Yeni merkez stok",
                min_value=0,
                step=1,
                value=int(item["stock"] or 0)
            )
            if st.form_submit_button("Stoku kaydet"):
                sb.table("products").update({
                    "stock": int(qty),
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }).eq("sku", sku).execute()
                st.success("Stok kaydedildi.")
                st.rerun()

with t3:
    st.write("Koza Dükkan başlangıç Excel dosyanı buradan yükleyebilirsin.")
    up = st.file_uploader("Excel dosyası seç (.xlsx)", type=["xlsx"])

    if up and st.button("Ürünleri içe aktar"):
        try:
            n = import_excel(up, sb)
            st.success(f"{n} ürün kaydı aktarıldı veya güncellendi.")
            st.rerun()
        except Exception as e:
            st.error(f"Aktarım yapılamadı: {e}")

    st.caption("Alış fiyatı 0 olan kayıtlar korunur. Aynı barkodlu farklı SKU kayıtları birleştirilmez.")
