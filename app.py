"""BUders Videosu Eslestirici: ders sec -> PDF yukle -> eslesen videolari gor.

Calistirma: calistir.bat (Windows) / calistir.command (Mac, Linux)
"""
import concurrent.futures as cf
import datetime
import html
import json
import math
import os
import re
import sys
import tempfile
import time

import streamlit as st

KLASOR = os.path.dirname(os.path.abspath(__file__))
os.chdir(KLASOR)

sys.path.insert(0, KLASOR)
import eslestirme

DUSUNME_DUZEYI = "medium"
KOSU_SAYISI = 3

st.set_page_config(page_title="BUders Videosu Eşleştirici", page_icon="■", layout="centered")
try:
    st.markdown(f"<style>{open(os.path.join(KLASOR, 'tema.css'), encoding='utf-8').read()}</style>", unsafe_allow_html=True)
except OSError:
    pass


MAKS_MB, MAKS_SAYFA = 200, 250
MAKS_PDF = 6
PDF_KUTU_YUKSEKLIGI = 720
PDF_PARALEL = 3
PDF_SUTUN = 3
MAKS_DERS = 3
KUCULTME_ESIGI_MB = 30
KUCULTME_HEDEFI_MB = 30
KUCULTME_SEVIYELERI = ((200, 80), (150, 75), (120, 70), (100, 60), (80, 50))


def engel_var_mi(pdf_baytlari):
    """Analize baslamadan once sinirlari kontrol eder; sorun varsa kullaniciya gosterilecek metni dondurur."""
    if len(pdf_baytlari) > MAKS_MB * 1024 * 1024:
        return f"PDF çok büyük (en fazla {MAKS_MB} MB)."
    try:
        import pymupdf
        sayfa = len(pymupdf.open(stream=pdf_baytlari, filetype="pdf"))
        if sayfa > MAKS_SAYFA:
            return f"PDF çok uzun ({sayfa} sayfa, en fazla {MAKS_SAYFA})."
    except Exception:
        return "Bu dosya geçerli bir PDF gibi görünmüyor."
    return None


@st.cache_data
def dersleri_getir():
    return eslestirme.ders_listesi()


GUNLUK_DOSYASI = "calisma_gunlugu.jsonl"


def calismayi_kaydet(pdf_adi, ders, kullanim, sure_sn, cikti, bilgi=None, ekstra=None):
    kesin, olasi = tum_videolar(cikti)
    satir = {"zaman": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "pdf": pdf_adi, "ders": eslestirme.ders_metni(ders),
             "model": (bilgi or {}).get("model"), "dusunme": DUSUNME_DUZEYI, "sure_sn": round(sure_sn, 1),
             "girdi_token": (kullanim or {}).get("girdi"), "cikti_token": (kullanim or {}).get("cikti"),
             "kesin_video": len(kesin), "olasi_video": len(olasi),
             "kosu": (bilgi or {}).get("kosu"), "manuel_video": (bilgi or {}).get("manuel"),
             "ekstra_istek_uzunlugu": len(ekstra or "")}
    try:
        with open(GUNLUK_DOSYASI, "a", encoding="utf-8") as f:
            f.write(json.dumps(satir, ensure_ascii=False) + "\n")
    except OSError:
        pass


def pdf_kucult(pdf_baytlari):
    """Buyuk PDF'i modele gonderilebilir boyuta indirir. Metin katmani korunur; yalnizca sayfa goruntuleri kucultulur.
    HIZLI yontem: once PDF'ten birkac sayfa orneklenip her kalite seviyesinde kucuk bir deneme yapilir ve toplam boyut tahmin
    edilir; hedefi (KUCULTME_HEDEFI_MB) tutan EN YUKSEK kalite secilir ve tum PDF'e TEK GECISTE uygulanir (gereksiz kalite kaybi
    olmaz, 285 MB'lik PDF ~15 sn). Tahmin tutmazsa bir sonraki dusuk seviyeye gecilir. Hata olursa PDF oldugu gibi doner."""
    import pymupdf
    hedef = KUCULTME_HEDEFI_MB * 1024 * 1024
    try:
        belge = pymupdf.open(stream=pdf_baytlari, filetype="pdf")
        n = len(belge)
        ornek = sorted({round(i * (n - 1) / 3) for i in range(4)}) if n > 4 else list(range(n))

        def tahmini_boyut(dpi, kalite):
            mini = pymupdf.open()
            for s in ornek:
                mini.insert_pdf(belge, from_page=s, to_page=s)
            mini.rewrite_images(dpi_threshold=int(dpi * 1.2), dpi_target=dpi, quality=kalite)
            return len(mini.tobytes(garbage=2, deflate=True)) / len(ornek) * n

        baslangic = len(KUCULTME_SEVIYELERI) - 1
        for i, (dpi, kalite) in enumerate(KUCULTME_SEVIYELERI):
            if tahmini_boyut(dpi, kalite) <= hedef:
                baslangic = i
                break
        en_iyi = pdf_baytlari
        for dpi, kalite in KUCULTME_SEVIYELERI[baslangic:]:
            belge = pymupdf.open(stream=pdf_baytlari, filetype="pdf")
            belge.rewrite_images(dpi_threshold=int(dpi * 1.2), dpi_target=dpi, quality=kalite)
            aday = belge.tobytes(garbage=2, deflate=True)
            if len(aday) < len(en_iyi):
                en_iyi = aday
            if len(en_iyi) <= hedef * 1.2:
                break
        return en_iyi
    except Exception:
        return pdf_baytlari


def api_ile_analiz(pdf_baytlari, ders, ekstra=None, anahtar=None):
    """PDF + dersin video listesini modele gonderir (dusunme duzeyi sabit: medium); PDF KOSU_SAYISI kez paralel calistirilir ve
    birlestirilir (bkz. eslestirme.birlestir). Model, hesaptaki en ucuz uygun modeldir (luna -> sol -> astra); 404 verirse sonrakine gecilir.
    Birden fazla PDF ayni anda islenebildigi icin bu fonksiyon arayuze (st.*) ve stdout'a dokunmaz.
    Donus: (cikti, kullanim, bilgi); hata durumunda (None, hata_metni, None)."""
    videolar, katalog = eslestirme.katalog_olustur(ders)
    istem = eslestirme.istem_olustur(ders, katalog, ekstra)
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as t:
        t.write(pdf_baytlari)
        yol = t.name
    sayfa_metinleri = eslestirme.pdf_sayfa_metinleri(yol)
    son_hata = "model bulunamadi (404)"
    try:
        for model, _, model_uyari in eslestirme.model_sirasi(anahtar):
            try:
                r = eslestirme.cok_kosu(yol, istem, videolar, model, DUSUNME_DUZEYI, KOSU_SAYISI, sayfa_metinleri, anahtar)
            except SystemExit as e:
                son_hata = str(e.code)
                print(f"Analiz hatasi ({model}): {son_hata}", file=sys.stderr)
                if "404" in son_hata:
                    continue
                return None, son_hata, None
            return r["cikti"], r["kullanim"], {"kosu": r["kosu"], "hedef": r["hedef"], "manuel": len(r["manuel"]),
                                               "model": model, "model_uyari": model_uyari}
        return None, son_hata, None
    except Exception as e:
        print(f"Analiz hatasi: {type(e).__name__}: {e}", file=sys.stderr)
        return None, f"{type(e).__name__}: {e}", None
    finally:
        os.unlink(yol)


def sayfa_kumesi(metin):
    """'13-19', '1-6, 18', '2,3' gibi metinlerden sayfa numaralari kumesi."""
    s = set()
    for a, b, tek in re.findall(r"(\d+)\s*[-–]\s*(\d+)|(\d+)", str(metin or "")):
        if tek:
            s.add(int(tek))
        elif int(a) <= int(b) and int(b) - int(a) < 300:
            s.update(range(int(a), int(b) + 1))
    return s


def sayfa_metni(s):
    """{12,13,14,15,16,19} -> 'Sayfa 12-16, 19'"""
    if not s:
        return ""
    l = sorted(s)
    parcalar, bas, onceki = [], l[0], l[0]
    for x in l[1:]:
        if x == onceki + 1:
            onceki = x
            continue
        parcalar.append((bas, onceki))
        bas = onceki = x
    parcalar.append((bas, onceki))
    return "Sayfa " + ", ".join(f"{a}-{b}" if a != b else f"{a}" for a, b in parcalar)


def video_link(v):
    return f"[{v['baslik']}]({v['url']}) ↗"


def video_haritasi(cikti):
    """url -> {'v': video, 'rol': 'ana'|'soru'|'olasi', 'sayfa': {..}, 'konular': [(ana_konu, alt_konu, sayfa_kumesi)]}
    Bir video birden fazla alt konuda gecebilir: sayfalari birlestirilir. Rol: ana > soru > olasi."""
    oncelik = {"ana": 0, "soru": 1, "olasi": 2}
    kayit = {}
    for k in cikti:
        for a in k["alt_konular"]:
            sk_alt = sayfa_kumesi(a["slaytlar"])
            for liste, rol in ((a["videolar"], "ana"), (a.get("soru_videolari", []), "soru"), (a["olasi_videolar"], "olasi")):
                for v in liste:
                    sk = sayfa_kumesi(v["sayfalar"]) if v.get("sayfalar") else sk_alt
                    kayit.setdefault(v["url"], {"v": v, "girdiler": []})["girdiler"].append((rol, k["konu"], a["alt_konu"], sk))
    harita = {}
    for url, d in kayit.items():
        en_iyi = min(oncelik[g[0]] for g in d["girdiler"])
        rol = [r for r, o in oncelik.items() if o == en_iyi][0]
        girdiler = [g for g in d["girdiler"] if g[0] == rol]
        if rol == "ana" and eslestirme.soru_tipi(d["v"]["baslik"]):
            rol = "soru"
        harita[url] = {"v": d["v"], "rol": rol, "konular": [(g[1], g[2], g[3]) for g in girdiler],
                       "sayfa": set().union(*(g[3] for g in girdiler))}
    return harita


def tum_videolar(cikti):
    """Tekrarsiz kesin video listesi (model + otomatik soru) ve olasi listesi."""
    kesin, olasi = {}, {}
    for k in cikti:
        for a in k["alt_konular"]:
            for v in a["videolar"] + a.get("soru_videolari", []):
                kesin.setdefault(v["url"], v)
            for v in a["olasi_videolar"]:
                olasi.setdefault(v["url"], v)
    for u in kesin:
        olasi.pop(u, None)
    return kesin, olasi


def videosuz_konular(cikti):
    """Videosu bulunamayan alt konular: [(ana_konu, alt_konu, 'Sayfa 5-6', aciklama)]"""
    return [(k["konu"], a["alt_konu"], sayfa_metni(sayfa_kumesi(a["slaytlar"])), a.get("aciklama") or "")
            for k in cikti for a in k["alt_konular"] if a["durum"] == "eslesme_yok" or not a["videolar"]]


BULUNAMAYAN_ACIKLAMA = ("Bu konular için eşleşen video bulunamadı. Bu konular başka bir videoda anlatılıyor olabilir "
                        "ya da eşleşen video bulunmayabilir: MANUEL KONTROL EDİN.")
UZAK_ESIK = 3


def uzak_videolar(harita, ders):
    """{url: bolum_adi}: sitede diger eslesen videolardan cok uzak bir bolumde duran (ve o bolumde en fazla 2 eslesmesi olan) videolar.
    Uzaklik = BUders'in ders icindeki bolum sirasi farki. Yanlis degil ama konu olarak alakasiz olabilir -> MANUEL KONTROL."""
    sira = {}
    for r in eslestirme.katalog_olustur(ders)[0]:
        sira.setdefault(r["bolum"], len(sira))
    sayac = {}
    for e in harita.values():
        if e["rol"] in ("ana", "soru"):
            sayac[e["v"]["bolum"]] = sayac.get(e["v"]["bolum"], 0) + 1
    uzak = {}
    for e in harita.values():
        b = e["v"]["bolum"]
        if e["rol"] not in ("ana", "soru") or b not in sira or sayac.get(b, 0) > 2:
            continue
        digerleri = [sira[x] for x in sayac if x != b and x in sira]
        if digerleri and min(abs(sira[b] - d) for d in digerleri) >= UZAK_ESIK:
            uzak[e["v"]["url"]] = b
    return uzak


def yakin_videolar(harita, ana_konu, sayfalar, adet=2, en_uzak=1):
    """Videosu bulunamayan konuya sayfa olarak en yakin (en fazla 'en_uzak' sayfa farkli) eslesmis ana videolar.
    Amac: kullanici elle kontrol ederken 'belki su videoda anlatiliyor' ipucu."""
    adaylar = []
    for e in harita.values():
        if e["rol"] != "ana" or not e["sayfa"] or not any(kn == ana_konu for kn, _, _ in e["konular"]):
            continue
        uzak = min(abs(a - b) for a in sayfalar for b in e["sayfa"]) if sayfalar else 99
        if uzak <= en_uzak:
            adaylar.append((uzak, e))
    adaylar.sort(key=lambda x: x[0])
    return [e for _, e in adaylar[:adet]]


KUCUK_KELIMELER = {"ve", "ile", "veya", "ya", "da", "de", "ki", "mi", "mı", "mu", "mü", "için", "gibi"}


def _ilk_harf_buyuk(w):
    """Kelimenin ilk HARFINI Türkçe kurala göre büyütür (i→İ, ı→I). Başındaki parantez/tırnak atlanır, gerisine dokunulmaz."""
    for i, c in enumerate(w):
        if c.isdigit():
            return w
        if c.isalpha():
            return w[:i] + {"i": "İ", "ı": "I"}.get(c, c.upper()) + w[i + 1:]
    return w


def konu_basligi(s):
    """'Türev uygulamaları ve L’Hôpital kuralı' → 'Türev Uygulamaları ve L’Hôpital Kuralı' (ve, ile gibi bağlaçlar küçük kalır)."""
    sonuc = []
    for n, w in enumerate(str(s).split(" ")):
        cirdek = eslestirme.kucuk(w.strip("()[]\"'’“”,.:;"))
        if (n > 0 and cirdek in KUCUK_KELIMELER) or len(cirdek) <= 1:
            sonuc.append(w)
        else:
            sonuc.append("-".join(_ilk_harf_buyuk(p) for p in w.split("-")))
    return " ".join(sonuc)


def isaretli_mi(v, uzak):
    """Tek sabit ibare (MANUEL KONTROL EDİN) için: uzak bölüm, güvence ya da tüm taramalarda çıkmama."""
    return bool(uzak.get(v["url"]) or v.get("guvence") or v.get("manuel"))


def liste_verisi(cikti, harita):
    """'Konuya göre liste' için: [(konu_basligi, 'Sayfa 1-2', [e, ...]), ...] (e = video_haritasi girdisi, tekrarsız)."""
    sonuc = []
    for k in cikti:
        konu_sayfa = set().union(*(sayfa_kumesi(a["slaytlar"]) for a in k["alt_konular"])) if k["alt_konular"] else set()
        gorulen, videolar = set(), []
        for a in k["alt_konular"]:
            for v in a["videolar"] + a.get("soru_videolari", []):
                e = harita[v["url"]]
                if v["url"] not in gorulen and e["rol"] in ("ana", "soru"):
                    gorulen.add(v["url"])
                    videolar.append(e)
        sonuc.append((konu_basligi(k["konu"]), sayfa_metni(konu_sayfa), videolar))
    return sonuc


def liste_metni(cikti, ders, harita, uzak, olasi, yok):
    """İndirilecek TXT: 'Konuya göre liste' sekmesindeki her şey (konu başlıkları, videolar, linkler, sayfalar) + videosu bulunamayan konular."""
    def satir(e):
        v = e["v"]
        sayfa = f" ({sayfa_metni(e['sayfa'])})" if e["sayfa"] else ""
        return [f"  - {v['baslik']}{sayfa}" + ("   [MANUEL KONTROL EDİN]" if isaretli_mi(v, uzak) else ""), f"    {v['url']}"]

    s = [f"Ders: {eslestirme.ders_metni(ders)}", ""]
    for baslik, sayfa, videolar in liste_verisi(cikti, harita):
        s.append(baslik + (f"  ({sayfa})" if sayfa else ""))
        for e in videolar:
            s += satir(e)
        if not videolar:
            s.append("  (bu konu için video bulunamadı)")
        s.append("")
    if olasi:
        s += ["Olası (emin olunamayanlar)"]
        for u in olasi:
            s += satir(harita[u])
        s.append("")
    if yok:
        s += ["Videosu bulunamayan konular", BULUNAMAYAN_ACIKLAMA, ""]
        for _, alt, sayfa, _ in yok:
            s.append(f"  - {alt}" + (f" ({sayfa})" if sayfa else ""))
    return "\n".join(s) + "\n"


def ayrintilar(baslik, icerik, acik=False):
    """Açılır-kapanır bölüm (HTML <details>). Streamlit expander'ları iç içe konulamadığı için PDF penceresinin (expander) içinde bu kullanılır."""
    return f'<details class="dt"{" open" if acik else ""}><summary>{html.escape(baslik)}</summary><div class="dg">{icerik}</div></details>'


def bol(ogeler, agirlik, k):
    """Sırayı bozmadan öğeleri k bitişik gruba böler (grupların toplam ağırlığı birbirine yakın). Boş grup döndürülmez."""
    if k <= 1 or len(ogeler) <= 1:
        return [ogeler]
    hedef = sum(agirlik(o) for o in ogeler) / k
    gruplar, birikim = [[] for _ in range(k)], 0
    for o in ogeler:
        w = agirlik(o)
        gruplar[min(k - 1, int((birikim + w / 2) / hedef))].append(o)
        birikim += w
    return [g for g in gruplar if g]


def sonucu_goster(cikti, ders, ad=None, onek="", sutun=1):
    """Tek PDF'in analizi: sayaçlar + 'Konuya göre liste' + videosu bulunamayan konular + TXT indirme.
    sutun: konuların kaç yatay sütuna bölüneceği (birden fazla PDF'te PDF penceresi geniştir)."""
    kesin, olasi = tum_videolar(cikti)
    yok = videosuz_konular(cikti)
    harita = video_haritasi(cikti)
    uzak = uzak_videolar(harita, ders)

    c1, c2, c3 = st.columns(3)
    c1.metric("Eşleşen video", len(kesin))
    c2.metric("Olası video", len(olasi))
    c3.metric("Videosu olmayan konu", len(yok))

    def liste_blogu(oge):
        baslik, sayfa, videolar = oge
        st.markdown(f"**{baslik}**" + (f"  ·  {sayfa}" if sayfa else ""))
        for e in videolar:
            v = e["v"]
            isaret = ' <span class="mk">MANUEL KONTROL EDİN</span>' if isaretli_mi(v, uzak) else ""
            st.markdown(f"- {video_link(v)}  `{sayfa_metni(e['sayfa'])}`{isaret}", unsafe_allow_html=True)

    gruplar = bol(liste_verisi(cikti, harita), lambda oge: 1 + len(oge[2]), sutun)
    kutular = st.columns(len(gruplar), gap="large") if len(gruplar) > 1 else [st.container()]
    for kutu, grup in zip(kutular, gruplar):
        with kutu:
            for oge in grup:
                liste_blogu(oge)
    if olasi:
        st.markdown("---\n**Olası (emin olunamayanlar)**")
        for u, v in olasi.items():
            isaret = ' <span class="mk">MANUEL KONTROL EDİN</span>' if isaretli_mi(v, uzak) else ""
            st.markdown(f"- {video_link(v)}  `{sayfa_metni(harita[u]['sayfa'])}`{isaret}", unsafe_allow_html=True)

    if yok:
        govde = f'<div class="kt">{html.escape(BULUNAMAYAN_ACIKLAMA)}</div>'
        for ana, alt, sayfa, _ in yok:
            govde += f'<div class="yk">{html.escape(alt)}' + (f" ({html.escape(sayfa)})" if sayfa else "") + "</div>"
            for e in yakin_videolar(harita, ana, sayfa_kumesi(sayfa)):
                govde += (f'<div class="yi">ipucu: <a href="{html.escape(e["v"]["url"], quote=True)}" target="_blank" rel="noopener">'
                          f'{html.escape(e["v"]["baslik"])}</a> ({html.escape(sayfa_metni(e["sayfa"]))})</div>')
        st.markdown(ayrintilar(f"Videosu bulunamayan konular ({len(yok)})", govde, acik=True), unsafe_allow_html=True)

    st.divider()
    st.download_button("Sonucu indir (TXT)", liste_metni(cikti, ders, harita, uzak, olasi, yok),
                       file_name=f"{ad or 'sonuc'}_video_listesi.txt", mime="text/plain", key=f"{onek}indir")


def pdf_basligi(ad):
    """Her PDF blogunun sol ustundeki dosya adi seridi."""
    st.markdown(f'<div class="pdfb">{html.escape(ad)}</div>', unsafe_allow_html=True)


def genis_yap(n):
    """Birden fazla PDF varsa sayfa genisler (PDF'ler yan yana dizilecek); tek PDF'te dar, okunakli sutun kalir."""
    if n > 1:
        st.markdown("<style>.block-container{max-width:1500px !important}</style>", unsafe_allow_html=True)


def md_kacis(ad):
    """Dosya adı expander başlığında markdown olarak okunur: özel karakterleri kaçır (alt çizgi, yıldız vb. biçim bozmasın)."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|~<>$])", r"\\\1", ad)


def yerlesim(adlar):
    """PDF başına bir kutu. Tek PDF: üstte dosya adı şeridi + analiz. Birden fazla PDF: her biri TAM GENİŞLİKTE, üstte dosya adı
    olan açılır-kapanır pencere (kapatınca yalnızca adı kalır); PDF'ler alt alta dizilir."""
    if len(adlar) == 1:
        kutu = st.container()
        with kutu:
            pdf_basligi(adlar[0])
        return [kutu]
    return [st.expander(md_kacis(ad), expanded=True) for ad in adlar]


def govde_alani(n):
    """PDF analizinin konacağı alan. Birden fazla PDF'te sabit yükseklikli, kendi içinde kayan kutu (sayfa çok uzamaz, sonraki
    PDF pencerelerine hızlı inilir; içerik yatay sütunlara bölünür). Tek PDF'te normal akış."""
    return st.container(height=PDF_KUTU_YUKSEKLIGI, border=False) if n > 1 else st.container()


def sonucu_ciz(s, i, toplam):
    """Tek PDF'in sonucunu çizer (hata, uyarı ya da analiz). i: PDF sırası (widget anahtarlarının benzersiz olması için)."""
    if s.get("hata"):
        st.error(s["hata"])
        return
    if s.get("uyari"):
        st.warning(s["uyari"])
    if s.get("model_uyari"):
        st.warning(s["model_uyari"])
    sonucu_goster(s["cikti"], s["ders"], os.path.splitext(s["ad"])[0], onek=f"p{i}_", sutun=PDF_SUTUN if toplam > 1 else 1)


def hata_aciklamasi(metin):
    """API/analiz hatasini kullaniciya anlasilir bir cumleye cevirir."""
    m = str(metin or "")
    if "401" in m:
        return "OpenAI anahtarı geçersiz görünüyor. Girdiğiniz anahtarı kontrol edin."
    if "429" in m:
        return "OpenAI kota ya da bakiye sınırına takıldı. platform.openai.com adresinden bakiyenizi ve limitlerinizi kontrol edin."
    if "404" in m:
        return ("Kullanılabilir model bulunamadı. `.streamlit/secrets.toml` dosyasına MODEL = \"model-adı\" yazarak "
                "hesabınızdaki bir modeli seçebilirsiniz.")
    if "anahtari bulunamadi" in m:
        return "OpenAI anahtarı bulunamadı. Yukarıdaki kutuya anahtarınızı girin."
    return "Analiz yapılamadı. Lütfen biraz sonra tekrar deneyin."


def pdf_hesapla(ad, pdf_baytlari, ders, ekstra, anahtar=None):
    """Tek PDF icin tum adimlar: sinir kontrolu, gerekirse kucultme, 3 tarama, kayit. Arayuze (st.*) dokunmaz: ayri thread'de
    (birden fazla PDF ayni anda) calisir. Donus: sonuc sozlugu ({ad, ders, cikti, uyari} ya da {ad, hata})."""
    hata = engel_var_mi(pdf_baytlari)
    if hata:
        return {"ad": ad, "hata": hata}
    t0 = time.time()
    if len(pdf_baytlari) > KUCULTME_ESIGI_MB * 1024 * 1024:
        pdf_baytlari = pdf_kucult(pdf_baytlari)
    cikti, kullanim, kbilgi = api_ile_analiz(pdf_baytlari, ders, ekstra, anahtar)
    if cikti is None:
        return {"ad": ad, "hata": hata_aciklamasi(kullanim)}
    calismayi_kaydet(ad, ders, kullanim, time.time() - t0, cikti, kbilgi, ekstra)
    return {"ad": ad, "ders": ders, "cikti": cikti, "model_uyari": kbilgi.get("model_uyari"),
            "uyari": None if kbilgi["kosu"] == kbilgi["hedef"] else "Bazı taramalar tamamlanamadı; sonuç eksik olabilir."}


def sayfa_say(pdf_baytlari):
    """PDF'in sayfa sayisi (okunamazsa 0)."""
    try:
        import pymupdf
        return len(pymupdf.open(stream=pdf_baytlari, filetype="pdf"))
    except Exception:
        return 0


def tahmini_sure(sayfa, mb, esanli=1):
    """Bir PDF'in tahmini analiz suresi (sn). Olcumlerden: 12 sayfa ~40 sn, 20 sayfa ~50 sn, 31 sayfa ~80 sn, 77 sayfa ~280 sn
    (sayfa sayisiyla dogrusalin biraz ustunde artar). Kucultme gerekiyorsa MB basina ~0,2 sn; ayni anda birden fazla PDF islenirse
    her biri biraz yavaslar (olcum: 3 PDF ~%15). Bu bir TAHMINDIR: sayfa icerigine gore sapabilir."""
    sn = 14 + 2.0 * sayfa + 0.012 * sayfa ** 2
    if mb > KUCULTME_ESIGI_MB:
        sn += 0.2 * mb
    return sn * (1 + 0.08 * (max(esanli, 1) - 1))


def sure_metni(sn):
    sn = int(round(sn))
    return f"{sn // 60} dk {sn % 60:02d} sn" if sn >= 60 else f"{sn} sn"


def ilerleme_goster(yer, gecen, tahmin):
    """PDF'in kutusuna ilerleme cubugu cizer. Tahmin asilinca cubuk %95-99 arasinda yavasca ilerler ve metin durumu dürüstçe söyler."""
    if gecen < tahmin:
        oran = 0.95 * gecen / tahmin
        metin = f"İnceleniyor · tahmini süre {sure_metni(tahmin)} · geçen {sure_metni(gecen)}"
    else:
        oran = 0.95 + 0.04 * (1 - math.exp(-(gecen - tahmin) / tahmin))
        metin = f"Beklenenden uzun sürüyor, devam ediyor · geçen {sure_metni(gecen)}"
    yer.progress(oran, text=metin)


def pdf_calistir(i, ad, pdf_baytlari, ders, ekstra, baslama, anahtar=None):
    """Thread girisi: baslama zamanini kaydeder (sirada bekleyen PDF'te cubuk gosterilmesin), sonra pdf_hesapla."""
    baslama[i] = time.time()
    return pdf_hesapla(ad, pdf_baytlari, ders, ekstra, anahtar)


st.markdown('<div class="kicker">pdf → video</div>', unsafe_allow_html=True)
st.title("BUders Videosu Eşleştirici")
st.caption("Ders notlarınızı (PDF) yükleyin, konularla eşleşen ders videolarını bulalım.")

dersler = dersleri_getir()
if "sonuclar" not in st.session_state:
    st.session_state.sonuclar = []

with st.container(key="form"):
    sol, sag = st.columns(2, gap="medium")
    with sol:
        ders = st.multiselect("Ders seçin (birden fazla seçebilirsiniz)", list(dersler), default=list(dersler)[:1],
                              max_selections=MAKS_DERS, format_func=lambda d: f"{d}  ·  {dersler[d]} video",
                              help="Aramayı yalnızca seçtiğiniz derslerin videolarıyla yaparız. Notunuz birden fazla dersin konusunu kapsıyorsa "
                                   f"hepsini seçin (en fazla {MAKS_DERS}); az ders seçmek doğruluğu artırır ve hızlandırır.")
        ekstra = st.text_area("Ekstra istek (isteğe bağlı)", max_chars=eslestirme.EKSTRA_ISTEK_MAKS, height=68,
                              placeholder="Örn: Yalnızca işaretli soruların dahil olduğu konuları bul.",
                              help="Bu istek yalnızca bu analiz için kullanılır, kaydedilmez. Hangi konuların aranacağını daraltmak ya da "
                                   "yönlendirmek için yazın (ör. sadece belirli sayfalar, sadece işaretli sorular). Video seçme kuralları değişmez. "
                                   "Birden fazla PDF yüklediyseniz hepsine uygulanır.")
    with sag:
        pdfler = st.file_uploader(f"PDF dosyaları (en fazla {MAKS_PDF})", type=["pdf"], accept_multiple_files=True)
        st.caption("Çok uzun (yaklaşık 100+ sayfa) PDF'lerde analiz birkaç dakika sürer ve sonuçlar eksik olabilir.")
    # The visitor's own key lives only in this browser session; it is never written to disk.
    # Left empty, the local openai_anahtar.txt / env / secrets fallback is used (local runs).
    girilen_anahtar = st.text_input(
        "OpenAI API anahtarınız", type="password", placeholder="sk-...",
        help="Analiz sizin OpenAI hesabınızdan ücretlendirilir. Anahtar yalnızca bu oturumda kullanılır, hiçbir yere kaydedilmez. "
             "Anahtar almak için: https://platform.openai.com/api-keys").strip().strip("\"'")
    anahtar = girilen_anahtar or eslestirme.anahtari_bul()
    anahtar_hatasi = eslestirme.anahtar_sorunu(anahtar)
    if anahtar_hatasi:
        st.warning(anahtar_hatasi + " Yukarıdaki kutuya OpenAI API anahtarınızı girin.")
    if not ders:
        st.caption("En az bir ders seçin.")
    if len(pdfler) > MAKS_PDF:
        st.error(f"Aynı anda en fazla {MAKS_PDF} PDF yüklenebilir.")
    calistir = st.button("Analiz et", type="primary", disabled=not pdfler or not ders or len(pdfler) > MAKS_PDF or bool(anahtar_hatasi))

sonuc_alani = st.container()
if calistir:
    girdiler = [(f.name, f.getvalue()) for f in pdfler]
    n = len(girdiler)
    esanli = min(PDF_PARALEL, n)
    tahminler = [tahmini_sure(sayfa_say(b), len(b) / 1024 / 1024, esanli) for _, b in girdiler]
    st.session_state.sonuclar = []
    with sonuc_alani:
        st.divider()
        genis_yap(n)
        govdeler = []
        for kutu in yerlesim([ad for ad, _ in girdiler]):
            with kutu:
                with govde_alani(n):
                    govdeler.append(st.empty())
        for govde in govdeler:
            govde.caption("Sırada.")
        baslama, sonuclar = {}, [None] * n
        havuz = cf.ThreadPoolExecutor(max_workers=esanli)
        try:
            bekleyen = {havuz.submit(pdf_calistir, i, ad, baytlar, ders, ekstra, baslama, anahtar): i for i, (ad, baytlar) in enumerate(girdiler)}
            while bekleyen:
                bitenler, _ = cf.wait(list(bekleyen), timeout=1.0, return_when=cf.FIRST_COMPLETED)
                for f in bitenler:
                    i = bekleyen.pop(f)
                    try:
                        s = f.result()
                    except Exception as e:
                        print(f"PDF hatasi: {type(e).__name__}: {e}", file=sys.stderr)
                        s = {"ad": girdiler[i][0], "hata": "Analiz yapılamadı. Lütfen biraz sonra tekrar deneyin."}
                    sonuclar[i] = s
                    st.session_state.sonuclar = [x for x in sonuclar if x]
                    with govdeler[i].container():
                        sonucu_ciz(s, i, n)
                simdi = time.time()
                for i in bekleyen.values():
                    if i in baslama:
                        ilerleme_goster(govdeler[i], simdi - baslama[i], tahminler[i])
        finally:
            havuz.shutdown(wait=False, cancel_futures=True)
elif st.session_state.sonuclar:
    with sonuc_alani:
        st.divider()
        n = len(st.session_state.sonuclar)
        genis_yap(n)
        for i, (kutu, s) in enumerate(zip(yerlesim([s["ad"] for s in st.session_state.sonuclar]), st.session_state.sonuclar)):
            with kutu:
                with govde_alani(n):
                    sonucu_ciz(s, i, n)
