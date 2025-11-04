import os, json, math, re
import requests
import pandas as pd
import numpy as np
import streamlit as st
from datetime import datetime, timezone
from dateutil import parser as dtparser

# =========================
# Helpers
# =========================
def get_secret(name, default=None):
    try:
        return st.secrets.get(name, os.getenv(name, default))
    except Exception:
        return os.getenv(name, default)

def to_unix_seconds(t):
    if t is None:
        return None
    try:
        # numeric seconds
        return float(t)
    except Exception:
        pass
    # numeric ms
    try:
        if isinstance(t, (int, float)) and t > 1e12:
            return float(t) / 1000.0
    except Exception:
        pass
    try:
        dt = dtparser.parse(str(t))
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None

def first_non_none(*vals, default=None):
    for v in vals:
        if v is not None:
            return v
    return default

def from_dict(d, keys, default=None):
    for k in keys:
        if isinstance(d, dict) and k in d and d[k] is not None:
            return d[k]
    return default

# =========================
# Config
# =========================
APIFY_TOKEN = get_secret("APIFY_TOKEN", "")
OPENAI_API_KEY = get_secret("OPENAI_API_KEY", "")  # optional

SCRAPER_ACTOR_ID = "clockworks/tiktok-scraper"
TRENDS_ACTOR_ID  = "clockworks/tiktok-trends-scraper"

SCRAPER_URL = f"https://api.apify.com/v2/acts/{SCRAPER_ACTOR_ID.replace('/','~')}/run-sync-get-dataset-items"
TRENDS_URL  = f"https://api.apify.com/v2/acts/{TRENDS_ACTOR_ID.replace('/','~')}/run-sync-get-dataset-items"

# Default Saudi keywords (for auto-mode filtering/scoring)
DEFAULT_SA_KEYWORDS = [
    "saudi","ksa","riyadh","jeddah","makkah","madinah","khobar","dammam","qassim","tabuk","abha","hijaz","najd",
    "الرياض","جدة","مكة","المدينة","السعودية","السعودي","الشرقية","الخبر","الدمام","القصيم","تبوك","أبها","جازان","ينبع","نجران","حائل","عسير","الطايف","الطائف","الدرعية","كافد","البجيري"
]
KSA_DEFAULT_SEEDS = ["السعودية","الرياض","جدة","الدمام","عروض","مطاعم","فعاليات","ksa","saudi","riyadh"]

# =========================
# Trend metrics (3-day window)
# =========================
THREE_DAYS_HOURS = 72

def calc_er(stats: dict) -> float:
    views = max(int(from_dict(stats, ["playCount","play_count","views","viewCount"], 0) or 0), 1)
    likes = int(from_dict(stats, ["diggCount","likeCount","likes"], 0) or 0)
    comments = int(from_dict(stats, ["commentCount","comments"], 0) or 0)
    shares = int(from_dict(stats, ["shareCount","shares"], 0) or 0)
    return (likes + comments + shares) / views

def recency_boost(publish_time_unix: float) -> float:
    try:
        if publish_time_unix is None:
            return 0.0
        now = datetime.now(timezone.utc).timestamp()
        age_h = max((now - float(publish_time_unix)) / 3600.0, 0)
        if age_h <= 24: return 1.0
        if age_h >= THREE_DAYS_HOURS: return 0.0
        return 1.0 - ((age_h - 24) / (THREE_DAYS_HOURS - 24))
    except Exception:
        return 0.0

def trend_heat(stats: dict, publish_unix: float) -> float:
    views = int(from_dict(stats, ["playCount","play_count","views","viewCount"], 0) or 0)
    views_norm = math.log10(views + 1) / 6.0
    er = calc_er(stats)
    rb = recency_boost(publish_unix)
    return 0.4 * views_norm + 0.4 * er + 0.2 * rb

def rising_score(stats: dict, publish_unix: float) -> float:
    views = int(from_dict(stats, ["playCount","play_count","views","viewCount"], 0) or 0)
    er = calc_er(stats)
    rb = recency_boost(publish_unix)
    size_penalty = 1.0 / (1.0 + math.log10(views + 10))
    return (0.5 * rb + 0.4 * er + 0.1 * (math.log10(views + 1) / 6.0)) * size_penalty

def simple_topic_key(desc, hashtags):
    tags = []
    if isinstance(hashtags, list):
        tags = [str(t).strip().lstrip("#").lower() for t in hashtags if isinstance(t, str)]
    if tags:
        return tags[0]
    cap = (desc or "").strip()
    return cap.split()[0].lower() if cap else "misc"

def compute_sa_score(text: str, hashtags: list, author: str, keywords: list) -> int:
    blob = (text or "") + " " + " ".join([str(h) for h in (hashtags or [])]) + " " + (author or "")
    blob_l = blob.lower()
    return sum(1 for k in keywords if k in blob_l)

def sa_pass(text: str, hashtags: list, author: str, mode: str, keywords: list) -> bool:
    if mode == "Off": return True
    score = compute_sa_score(text, hashtags, author, keywords)
    return (score >= 2) if mode == "Strict" else (score >= 1)

# =========================
# Categories / Brands / Commerce signals
# =========================
CATEGORIES = {
    "العناية الشخصية | Personal Care": ["عناية","سيروم","مرطب","تونر","sunscreen","serum","moisturizer"],
    "مكياج | Makeup": ["فاونديشن","بودرة","روج","lipstick","concealer","blush","palette","mascara","eyeliner"],
    "عطور | Perfumes": ["عطر","عود","مسك","perfume","eau de parfum","edp","edt","oud"],
    "أجهزة شعر | Hair Devices": ["استشوار","سيشوار","فرشاة حرارية","curl","straightener","dyson","revlon"],
    "موضة/أزياء | Fashion": ["عباية","فستان","تيشيرت","hoodie","sneakers","abaya","dress","bag","handbag"],
    "مطاعم/كافيه | F&B": ["مطعم","منيو","عرض","برجر","قهوة","كافيه","cafe","menu","food"],
    "إلكترونيات | Electronics": ["ايفون","iphone","samsung","xiaomi","huawei","airpods","buds","laptop","ipad"],
    "منزل/مطبخ | Home": ["قدور","قلاية","airfryer","خلاط","محضر","ترتيب","منظمة","diffuser","معطر"],
    "لياقة/صحة | Fitness": ["مكمل","protein","preworkout","جهاز رياضي","treadmill","ميزان","vitamin"],
    "أخرى | Other": []
}

BRANDS = {
    "Faces": ["faces","ڤيسز","فيسز"], "Sephora": ["sephora","سيفورا"],
    "Nice One": ["niceone","نيس ون","نايس ون"], "Golden Scent": ["golden scent","قولدن سنت","جولدن سنت"],
    "Huda Beauty": ["huda beauty","هدى بيوتي"], "MAC": ["mac","ماك"], "NARS": ["nars","نارس"],
    "Fenty": ["fenty","فنتي"], "Shiseido": ["shiseido","شيسيدو"],
    "Ajmal": ["ajmal","اجمل"], "Arabian Oud": ["arabian oud","العربية للعود","العود العربي"],
    "Abdul Samad Al Qurashi": ["abdul samad","عبدالصمد القرشي","عبد الصمد القرشي"],
    "Namshi": ["namshi","نمشي"], "Shein": ["shein","شي ان","شي إن","شيئن"],
    "Zara": ["zara","زارا"], "H&M": ["h&m","اتش اند ام","اتش أند ام"],
    "Riva": ["riva","ريفا"], "Ounass": ["ounass","اوناس"], "Styli": ["styli","ستايلي","ستايللي"],
    "Noon": ["noon","نون"], "Amazon.sa": ["amazon","أمازون"],
    "Extra": ["extra","اكسترا"], "Xcite": ["xcite","اكسايت"], "Jarir": ["jarir","جرير"],
    "Carrefour": ["carrefour","كارفور"], "Dyson": ["dyson","دايسون"], "Revlon": ["revlon","ريفلون"],
    "Apple": ["iphone","apple","ايفون","ابل"], "Samsung": ["samsung","سامسونج"],
    "McDonald's": ["mcdonald","ماكدونالدز","ماك"], "Shawarmer": ["shawarmer","شاويرمر"],
    "Herfy": ["herfy","هرفي"], "Kudu": ["kudu","كودو"], "Starbucks": ["starbucks","ستاربكس"],
    "Dunkin": ["dunkin","دانكن"], "Tim Hortons": ["tim hortons","تيم هورتنز"],
}

PRICE_PATTERNS = [
    re.compile(r'(\d{2,5})\s*(?:ريال|ر\.س|رس|SAR)', re.IGNORECASE),
    re.compile(r'(?:SAR)\s*(\d{2,5})', re.IGNORECASE),
]
COUPON_PATTERNS = [
    re.compile(r'(?:كود|كوبون|code|coupon|promo)\s*[:：]?\s*([A-Z0-9]{3,12})', re.IGNORECASE),
    re.compile(r'(?:use|استخدم)\s*[:：]?\s*([A-Z0-9]{3,12})', re.IGNORECASE),
]
DISCOUNT_PATTERNS = [
    re.compile(r'(\d{1,2})\s*%', re.IGNORECASE),
    re.compile(r'(خصم|تخفيض)\s*(\d{1,2})\s*%', re.IGNORECASE),
]
AD_WORDS = {
    "خصم","كوبون","كود","برعاية","اعلان","إعلان","اشتر","اطلب","link in bio",
    "buy now","shop now","promo","coupon","discount","sale","code","store","checkout","cart","متجر","رابط","السلة"
}
AD_HASHTAGS = {"اعلان","إعلان","ad","sponsored","promo","خصومات","تخفيضات"}

def extract_prices(text: str):
    out = []
    t = (text or "")
    for p in PRICE_PATTERNS:
        for m in p.finditer(t):
            try:
                out.append((int(m.group(1)), "SAR"))
            except Exception:
                pass
    return out

def extract_coupons(text: str):
    out = set()
    t = (text or "")
    for p in COUPON_PATTERNS:
        for m in p.finditer(t):
            code = m.group(1).upper()
            if 3 <= len(code) <= 12:
                out.add(code)
    return list(out)

def extract_discount_percent(text: str):
    t = (text or "")
    percents = []
    for p in DISCOUNT_PATTERNS:
        for m in p.finditer(t):
            try:
                percents.append(int(m.group(1) if m.lastindex == 1 else m.group(2)))
            except Exception:
                pass
    return max(percents) if percents else None

def classify_category(desc: str, hashtags: list):
    text = f"{desc} {' '.join(hashtags or [])}".lower()
    for cat, kws in CATEGORIES.items():
        for kw in kws:
            if kw.lower() in text:
                return cat
    return "أخرى | Other"

def match_brand(desc: str, hashtags: list):
    text = f"{desc} {' '.join(hashtags or [])}".lower()
    for brand, variants in BRANDS.items():
        if any(v.lower() in text for v in variants):
            return brand
    return None

def commerce_intent_score(desc: str, hashtags: list, url: str):
    t = f"{desc} {' '.join(hashtags or [])} {(url or '')}".lower()
    score = 0.0
    if any(w in t for w in AD_WORDS): score += 0.35
    if any(h in t for h in AD_HASHTAGS): score += 0.2
    if "http" in t or "link" in t or "bio" in t: score += 0.15
    if PRICE_PATTERNS[0].search(t) or PRICE_PATTERNS[1].search(t): score += 0.3
    return min(score, 1.0)

# =========================
# Apify
# =========================
def apify_fetch(url, payload, token):
    r = requests.post(url, params={"token": token, "format":"json"}, json=payload or {}, timeout=300)
    try:
        r.raise_for_status()
    except Exception as e:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:500]}") from e
    data = r.json()
    if isinstance(data, dict):
        return data.get("items") or data.get("data") or data.get("results") or data
    return data

def fetch_scraper_by_hashtags(hashtags, max_items=80):
    payload = {"hashtags": hashtags or [], "maxItems": int(max_items)}
    payload = {k: v for k, v in payload.items() if v}
    return apify_fetch(SCRAPER_URL, payload, APIFY_TOKEN)

def fetch_trends_auto(max_items=120):
    payload = {"maxItems": int(max_items)}
    return apify_fetch(TRENDS_URL, payload, APIFY_TOKEN)

# =========================
# Normalize item
# =========================
def normalize_item(it, sa_keywords):
    stats = it.get("stats") or it.get("statistics") or {}
    create_time = first_non_none(
        it.get("createTime"), it.get("create_time"), it.get("create_date"),
        it.get("timestamp"), it.get("timestampMs"), it.get("time"), default=None
    )
    publish_unix = to_unix_seconds(create_time)
    desc = first_non_none(it.get("desc"), it.get("title"), it.get("text"), it.get("caption"), default="").strip()
    hashtags = it.get("hashtags") or it.get("tags") or []
    url = first_non_none(it.get("webVideoUrl"), it.get("videoUrl"), it.get("shareUrl"), default=None)
    author = first_non_none(it.get("authorName"), it.get("author"), it.get("uniqueId"), it.get("username"), default=None)

    # fallback stats if missing
    if not stats:
        stats = {
            "playCount": first_non_none(it.get("playCount"), it.get("views"), default=0),
            "diggCount": first_non_none(it.get("diggCount"), it.get("likes"), default=0),
            "commentCount": first_non_none(it.get("commentCount"), it.get("comments"), default=0),
            "shareCount": first_non_none(it.get("shareCount"), it.get("shares"), default=0),
        }

    heat = trend_heat(stats, publish_unix)
    rise = rising_score(stats, publish_unix)
    topic = simple_topic_key(desc, hashtags)
    sa_score = compute_sa_score(desc, hashtags, author, sa_keywords)

    return {
        "video_id": first_non_none(it.get("id"), it.get("awemeId"), it.get("videoId"), default=None),
        "author": author,
        "desc": desc,
        "hashtags": hashtags,
        "url": url,
        "views": int(from_dict(stats, ["playCount","play_count","views","viewCount"], 0) or 0),
        "likes": int(from_dict(stats, ["diggCount","likeCount","likes"], 0) or 0),
        "comments": int(from_dict(stats, ["commentCount","comments"], 0) or 0),
        "shares": int(from_dict(stats, ["shareCount","shares"], 0) or 0),
        "publish_time": create_time,
        "publish_unix": publish_unix,
        "er": calc_er(stats),
        "trend_heat": heat,
        "rising_score": rise,
        "topic_key": topic,
        "sa_score": sa_score,
        "raw": it
    }

# =========================
# UI
# =========================
st.set_page_config(page_title="TikTok SA Radar — ترند ومنتجات", layout="wide")
st.title("📊 TikTok Saudi Radar — ترند السعودية (AR/EN)")

with st.sidebar:
    st.header("⚙️ الإعدادات | Settings")
    st.markdown("• اترك حقل الهاشتاغات فارغًا لتفعيل **الوضع التلقائي** (Trends → Saudi filter)\n• اكتب هاشتاغات لتفعيل **الوضع اليدوي** | Leave empty for Auto, type hashtags for Manual.")
    seeds_text = st.text_area("هاشتاغات (اختياري) | Hashtags (optional, comma-separated)", "")
    per_total = st.number_input("أقصى عدد عناصر | Max items", min_value=10, max_value=300, value=120, step=10)
    filter_mode = st.selectbox("Saudi Filter (Strict / Soft / Off)", ["Soft","Strict","Off"], index=0)
    custom_kw = st.text_input("كلمات سعودية مخصصة | Custom KSA keywords (comma-separated)", "")
    comm_th = st.slider("عتبة المحتوى التجاري | Commercial intent threshold", 0.0, 1.0, 0.5, 0.05)
    only_3_days = st.checkbox("اعرض فقط آخر 3 أيام | Show last 3 days only", value=True)
    show_debug = st.toggle("إظهار لوحة التشخيص | Show Debug panel", value=False)
    run_btn = st.button("🚀 تشغيل الآن | Run now")

if run_btn:
    if not APIFY_TOKEN:
        st.error("الرجاء ضبط APIFY_TOKEN في Secrets | Please set APIFY_TOKEN in Secrets")
        st.stop()

    hashtags = [s.strip().lstrip("#") for s in seeds_text.split(",") if s.strip()]
    auto_mode = (len(hashtags) == 0)

    sa_keywords = DEFAULT_SA_KEYWORDS.copy()
    if custom_kw.strip():
        sa_keywords += [k.strip().lower() for k in custom_kw.split(",") if k.strip()]

    # Fetch
    try:
        if auto_mode:
            items = fetch_trends_auto(max_items=int(per_total))
        else:
            items = fetch_scraper_by_hashtags(hashtags=hashtags, max_items=int(per_total))
    except Exception as e:
        st.error(f"فشل الجلب من Apify: {e}")
        st.stop()

    if not items and auto_mode:
        st.warning("ترند لم يرجّع عناصر. سنجرب بذور سعودية افتراضية. | Trends returned empty; trying KSA seeds.")
        try:
            items = fetch_scraper_by_hashtags(KSA_DEFAULT_SEEDS, max_items=int(per_total))
        except Exception as e:
            st.error(f"فشل حتى مع البذور الافتراضية: {e}")
            st.stop()

    if not items:
        st.warning("لا توجد نتائج من المصدر | No items from source.")
        st.stop()

    # Normalize
    rec_all = [normalize_item(it, sa_keywords) for it in items]

    # 3-day window filter (optional)
    if only_3_days:
        now = datetime.now(timezone.utc).timestamp()
        rec_all = [r for r in rec_all if (r["publish_unix"] is not None and (now - r["publish_unix"]) <= THREE_DAYS_HOURS*3600)]

    if auto_mode:
        used_mode = filter_mode
        filtered = [r for r in rec_all if sa_pass(r["desc"], r["hashtags"], r["author"], filter_mode, sa_keywords)]
        if not filtered and filter_mode == "Strict":
            filtered = [r for r in rec_all if sa_pass(r["desc"], r["hashtags"], r["author"], "Soft", sa_keywords)]
            used_mode = "Soft"
        if not filtered:
            filtered = sorted(rec_all, key=lambda x: (x["sa_score"], x["trend_heat"]), reverse=True)
            used_mode = "Off (ranked by sa_score)"
        df = pd.DataFrame(filtered)
        st.caption(f"Saudi Filter: **{used_mode}** | بعد الفلترة: {len(df)} من {len(rec_all)} (Auto mode)")
    else:
        df = pd.DataFrame(rec_all)
        st.caption(f"Manual mode. إجمالي العناصر: {len(df)}")

    if df.empty:
        st.warning("لا توجد عناصر بعد الفلترة. جرّب Soft/Off أو أضف كلمات سعودية. | No items after filtering.")
        if show_debug and items:
            with st.expander("Debug — Raw first item"):
                st.json(items[0])
        st.stop()

    # Enrich for Products Radar
    df["blob"] = df.apply(lambda r: f"{r['desc']} {' '.join(r['hashtags'] or [])}".strip(), axis=1)
    df["prices"] = df["blob"].apply(extract_prices)
    df["price_min"] = df["prices"].apply(lambda lst: min([p[0] for p in lst]) if lst else None)
    df["price_max"] = df["prices"].apply(lambda lst: max([p[0] for p in lst]) if lst else None)
    df["discount_pct"] = df["blob"].apply(extract_discount_percent)
    df["coupons"] = df["blob"].apply(extract_coupons)
    df["commerce_intent"] = df.apply(lambda r: commerce_intent_score(r["desc"], r["hashtags"], r["url"]), axis=1)
    df["category"] = df.apply(lambda r: classify_category(r["desc"], r["hashtags"]), axis=1)
    df["brand"] = df.apply(lambda r: match_brand(r["desc"], r["hashtags"]), axis=1)

    df_prod = df[df["commerce_intent"] >= comm_th].copy()

    # Aggregations
    topic_groups = df.groupby("topic_key", as_index=False).agg(
        topic_heat=("trend_heat","sum"),
        rising_avg=("rising_score","mean"),
        videos_count=("video_id","count"),
        avg_er=("er","mean"),
        avg_views=("views","mean"),
        sa_sum=("sa_score","sum"),
    ).sort_values(["sa_sum","topic_heat","videos_count"], ascending=[False, False, False])

    products = (df_prod
        .groupby(["category","brand"], dropna=False, as_index=False)
        .agg(
            videos=("video_id","count"),
            avg_price=("price_min","mean"),
            min_price=("price_min","min"),
            max_price=("price_max","max"),
            avg_er=("er","mean"),
            avg_heat=("trend_heat","mean"),
            avg_rising=("rising_score","mean"),
            avg_intent=("commerce_intent","mean")
        )
        .sort_values(["videos","avg_rising","avg_heat"], ascending=[False, False, False])
    )

    # Top coupons
    all_coupons = []
    for lst in df_prod["coupons"]:
        if lst: all_coupons.extend(lst)
    top_coupons = pd.DataFrame(pd.Series(all_coupons).value_counts().head(30)).reset_index()
    top_coupons.columns = ["coupon","mentions"]

    # Tabs
    tab1, tab2, tab3, tab4, tab5 = st.tabs([
        "🔥 Trending Now | الترند الآن",
        "📈 Rising Soon | مرشّحة للصعود",
        "🧩 Topics Radar | رادار المواضيع",
        "🛒 Products Radar | رادار المنتجات",
        "🛠️ Debug | تشخيص"
    ])

    with tab1:
        st.subheader("🔥 Trending Now | الترند الآن")
        top_trending = df.sort_values(["trend_heat","sa_score"], ascending=[False, False]).head(40)
        st.dataframe(
            top_trending[[
                "video_id","author","views","likes","comments","shares","er",
                "trend_heat","sa_score","topic_key","url","desc"
            ]],
            use_container_width=True
        )

    with tab2:
        st.subheader("📈 Rising Soon | مرشّحة للصعود")
        rising = df.sort_values(["rising_score","sa_score"], ascending=[False, False]).head(40)
        st.dataframe(
            rising[[
                "video_id","author","views","likes","comments","shares","er",
                "rising_score","sa_score","topic_key","url","desc"
            ]],
            use_container_width=True
        )

    with tab3:
        st.subheader("🧩 Topics Radar | رادار المواضيع")
        st.dataframe(topic_groups, use_container_width=True)

    with tab4:
        st.subheader("🛒 Products Radar | رادار المنتجات")
        st.caption(f"Commercial threshold = {comm_th} | إجمالي فيديوهات تجارية: {len(df_prod)}")
        st.markdown("**Products by Category/Brand | المنتجات حسب الفئة/البراند**")
        st.dataframe(products, use_container_width=True)
        st.markdown("**Top Coupons | أفضل الأكواد**")
        if not top_coupons.empty:
            st.dataframe(top_coupons, use_container_width=True)
        else:
            st.info("لا توجد أكواد واضحة في النتائج الحالية | No clear coupons found.")
        st.markdown("**Samples per Category (Top 3) | عينات لكل فئة (أعلى 3)**")
        for cat in products["category"].dropna().unique()[:8]:
            st.markdown(f"### {cat}")
            sample = (df_prod[df_prod["category"] == cat]
                        .sort_values(["rising_score","trend_heat"], ascending=False)
                        .head(3)[["author","brand","url","desc","price_min","discount_pct","coupons","commerce_intent"]])
            st.dataframe(sample, use_container_width=True)

        st.subheader("⬇️ Downloads | تنزيل")
        st.download_button("Download products.csv", products.to_csv(index=False).encode("utf-8"),
                           file_name="products_radar.csv", mime="text/csv")
        st.download_button("Download coupons.csv", top_coupons.to_csv(index=False).encode("utf-8"),
                           file_name="coupons_top.csv", mime="text/csv")

    with tab5:
        if show_debug:
            st.write("**Columns | الأعمدة**")
            st.write(list(df.columns))
            st.write("**Counts | الأعداد**", len(df))
            try:
                st.write("**Raw first item | أول عنصر خام**")
                st.json(df.iloc[0]["raw"])
            except Exception:
                st.write("No raw sample available.")
        else:
            st.info("فعّل 'Show Debug panel' من الشريط الجانبي | Enable from sidebar.")

    # Export
    st.subheader("⬇️ Export | تصدير")
    st.download_button("Download videos.csv", df.drop(columns=["raw"]).to_csv(index=False).encode("utf-8"),
                       file_name="videos_sa.csv", mime="text/csv")
    st.download_button("Download topics.csv",
                       topic_groups.to_csv(index=False).encode("utf-8"),
                       file_name="topics_sa.csv", mime="text/csv")

    st.success("تم التنفيذ ✔️ | Done ✔️")
else:
    st.info("اترك الهاشتاغات فارغة لتفعيل الوضع التلقائي (Trends → Saudi filter) أو اكتب هاشتاغات للوضع اليدوي. \nLeave hashtags empty for Auto mode or type them for Manual. تذكّر ضبط APIFY_TOKEN / Remember to set APIFY_TOKEN.")
