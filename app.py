import streamlit as st
import pandas as pd
import sqlite3
from pathlib import Path
from datetime import datetime

st.set_page_config(page_title='Koza Dükkan Stok Paneli', page_icon='📦', layout='wide')
DB = Path('koza_dukkan.db')
CHANNELS = ['Trendyol', 'Hepsiburada', 'N11', 'Amazon', 'PTT AVM']

def connect():
    c = sqlite3.connect(DB, check_same_thread=False)
    c.execute('''CREATE TABLE IF NOT EXISTS products (
        sku TEXT PRIMARY KEY, barcode TEXT, name TEXT, variant TEXT, brand TEXT,
        category TEXT, stock INTEGER DEFAULT 0, cost REAL DEFAULT 0, vat REAL DEFAULT 20,
        trendyol REAL, hepsiburada REAL, n11 REAL, amazon REAL, pttavm REAL,
        min_stock INTEGER DEFAULT 2, description TEXT, updated_at TEXT)''')
    c.commit()
    return c

def get_df(c):
    return pd.read_sql_query("""SELECT sku AS 'İç SKU', barcode AS 'Barkod', name AS 'Ürün Adı',
        variant AS 'Varyant', brand AS 'Marka', category AS 'Kategori', stock AS 'Merkez Stok',
        cost AS 'Alış Fiyatı', vat AS 'KDV (%)', trendyol AS 'Trendyol Fiyatı',
        hepsiburada AS 'Hepsiburada Fiyatı', n11 AS 'N11 Fiyatı', amazon AS 'Amazon Fiyatı',
        pttavm AS 'PTT AVM Fiyatı', min_stock AS 'Minimum Stok', description AS 'Açıklama'
        FROM products ORDER BY name""", c)

def import_excel(file, c):
    df = pd.read_excel(file, sheet_name='Program_Yukleme', dtype=str)
    df.columns = df.columns.astype(str).str.replace('\xa0', ' ', regex=False).str.strip()
    aliases = {
        'sku':['İç SKU','SKU','Stok Kodu'], 'barcode':['Orijinal Barkod / GTIN','Barkod'],
        'name':['Ürün Adı','Ürün adı','Urun Adi'], 'variant':['Renk / Varyant','Varyant'],
        'brand':['Marka'], 'category':['Kategori'], 'stock':['Merkez Stok','Stok','Adet','Depo Stoğu','Depo Stogu'],
        'cost':['Alış Fiyatı','Ürünün alış fiyatı','Alis Fiyati'], 'vat':['KDV (%)','KDV'],
        'trendyol':['Trendyol Fiyatı','Trendyol satış fiyatı','Trendyol Fiyati'],
        'hepsiburada':['Hepsiburada Fiyatı','Hepsiburada satış fiyatı'], 'n11':['N11 Fiyatı','N11 satış fiyatı'],
        'amazon':['Amazon Fiyatı','Amazon satış fiyatı'], 'pttavm':['PTT AVM Fiyatı','PTT AVM satış fiyatı'],
        'min_stock':['Minimum Stok','Minimum stok uyarısı'], 'description':['Açıklama','Ürün açıklaması']}
    cols = {k: next((x for x in opts if x in df.columns), None) for k,opts in aliases.items()}
    if not cols['barcode'] or not cols['name']:
        raise ValueError('Excel dosyasında Barkod ve Ürün Adı sütunları bulunamadı.')
    count = 0
    def val(row, key, default=''):
        col = cols[key]
        if not col or pd.isna(row[col]) or str(row[col]).strip() == '': return default
        return str(row[col]).strip()
    def num(x, default=0):
        try: return float(str(x).replace(',','.'))
        except: return default
    for i,row in df.iterrows():
        barcode, name = val(row,'barcode'), val(row,'name')
        if not barcode or barcode.lower() == 'nan' or not name or name.lower() == 'nan': continue
        sku = val(row,'sku',f'KD-{i+1:04d}')
        prices = [num(val(row,k),0) if val(row,k) else None for k in ['trendyol','hepsiburada','n11','amazon','pttavm']]
        values = (sku,barcode,name,val(row,'variant'),val(row,'brand'),val(row,'category'),
                  int(num(val(row,'stock'),0)),num(val(row,'cost'),0),num(val(row,'vat'),20),
                  *prices,int(num(val(row,'min_stock'),2)),val(row,'description'),datetime.now().isoformat(timespec='seconds'))
        c.execute('''INSERT INTO products VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
          ON CONFLICT(sku) DO UPDATE SET barcode=excluded.barcode,name=excluded.name,variant=excluded.variant,
          brand=excluded.brand,category=excluded.category,stock=excluded.stock,cost=excluded.cost,vat=excluded.vat,
          trendyol=excluded.trendyol,hepsiburada=excluded.hepsiburada,n11=excluded.n11,amazon=excluded.amazon,
          pttavm=excluded.pttavm,min_stock=excluded.min_stock,description=excluded.description,updated_at=excluded.updated_at''', values)
        count += 1
    c.commit()
    return count

c = connect()
st.title('📦 Koza Dükkan | Stok ve Ürün Paneli')
st.caption('Merkezi ürün kataloğu • stok takibi • pazaryerlerine ayrı fiyatlar')
st.warning('Bu ilk sürüm pazaryerlerine bağlı değildir; siparişleri otomatik çekmez ve kanallar arasında stok senkronizasyonu yapmaz. Gerçek ticari stok yönetimine geçmeden önce kalıcı veritabanı, yedekleme ve pazaryeri API bağlantıları kurulmalıdır.')
df = get_df(c)
t1,t2,t3 = st.tabs(['Genel Bakış','Ürünler','Excel Aktarımı'])
with t1:
    a,b,d = st.columns(3)
    a.metric('Ürün sayısı',len(df))
    b.metric('Toplam merkez stok',int(df['Merkez Stok'].fillna(0).sum()) if len(df) else 0)
    d.metric('Minimum stok seviyesinde',int((df['Merkez Stok'].fillna(0)<=df['Minimum Stok'].fillna(2)).sum()) if len(df) else 0)
    if len(df):
        low=df[df['Merkez Stok'].fillna(0)<=df['Minimum Stok'].fillna(2)]
        st.subheader('Stok uyarıları')
        st.dataframe(low[['İç SKU','Barkod','Ürün Adı','Merkez Stok','Minimum Stok']],use_container_width=True,hide_index=True)
    else: st.info('Henüz ürün aktarılmadı. Excel Aktarımı sekmesinden dosyanı yükleyebilirsin.')
with t2:
    q=st.text_input('Ürün adı, barkod veya SKU ara')
    shown=df
    if q and len(df):
        shown=df[df.astype(str).apply(lambda s:s.str.contains(q,case=False,na=False)).any(axis=1)]
    st.dataframe(shown,use_container_width=True,hide_index=True)
    st.download_button('Ürün listesini CSV indir',df.to_csv(index=False).encode('utf-8-sig'),'koza_urun_listesi.csv','text/csv')
    st.divider(); st.subheader('Merkez stok düzeltme')
    if len(df):
        sku=st.selectbox('Ürün seç',df['İç SKU'].tolist())
        item=df[df['İç SKU']==sku].iloc[0]
        with st.form('stock_form'):
            qty=st.number_input('Yeni merkez stok',min_value=0,step=1,value=int(item['Merkez Stok'] or 0))
            if st.form_submit_button('Stoku kaydet'):
                c.execute('UPDATE products SET stock=?,updated_at=? WHERE sku=?',(int(qty),datetime.now().isoformat(timespec='seconds'),sku)); c.commit(); st.success('Stok kaydedildi. Sayfayı yenileyebilirsin.')
with t3:
    st.write('Hazırladığımız Koza Dükkan başlangıç Excel dosyasını buradan yükleyebilirsin.')
    up=st.file_uploader('Excel dosyası seç (.xlsx)',type=['xlsx'])
    if up and st.button('Ürünleri içe aktar'):
        try:
            n=import_excel(up,c); st.success(f'{n} ürün kaydı aktarıldı veya güncellendi.'); st.rerun()
        except Exception as e: st.error(f'Aktarım yapılamadı: {e}')
    st.caption('Alış fiyatı 0 olan kayıtlar 0 olarak korunur. Aynı barkodlu farklı SKU kayıtları otomatik birleştirilmez.')
