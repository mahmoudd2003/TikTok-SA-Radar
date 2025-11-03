import os, json, math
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
    # numeric?
    try:
        return float(t)
    except Exception:
        pass
    # json timestamps like 1712345678901
    try:
        if isinstance(t, (int, float)) and t > 1e12:
            return float(t) / 1000.0
    except Exception:
        pass
    # parse string/datetime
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
OPENAI_API_KEY = get_secret("OPENAI_API_KEY", "")  # اختياري

SCRAPER_ACTOR_ID = "clockworks/tiktok-scraper"
TRENDS_ACTOR_ID  = "clockworks/tiktok-trends-scraper"

SCRAPER_URL = f"https://api.apify.com/v2/acts/{SCRAPER_ACTOR_ID.replace('/','~')}/run-sync-get-dataset-items"
TRENDS_URL  = f"https://api.apify.com/v2/acts/{TRENDS_ACTOR_ID.replace('/','~')}/run-sync-get-dataset-items"

# بذور سعودية احتياطية إذا لم يُرجع Trends شيئًا
KSA_DEFAULT_SEEDS = ["السعودية", "الرياض", "جدة", "الدمام", "عروض", "مطاعم", "فعاليات", "ترند", "ksa", "saudi", "riyadh"]

DEFAULT_SA_KEYWORDS = [
    "saudi","ksa","riyadh","jeddah","makkah","madinah","khobar","dammam","qassim","tabuk","abha","hijaz","najd",
    "السعودية","السعودي","الرياض","جدة","مكة","المدينة","الشرقية","الخبر","الدمام","القصيم","تبوك","أبها","جازان","ينبع","نجران","حائل","عسير","الطايف","الطائف","الدرعية","كافد","البجيري"
]

# =========================
# Metrics
# =========================
def calc_er(stats: dict) -> float:
    views = max(int(from_dict(stats, ["playCount","play_count","views","viewCount"], 0) or 0), 1)
    likes = int(from_dict(stats, ["diggCount","likeCount","likes"], 0) or 0)
    comments = int(from_dict(stats, ["commentCount","comments"], 0) or 0)
    shares = int(from_dict(stats, ["shareCount","shares"], 0) or 0)
    return (likes + comments + shares) / views

def recency_boost(publish_time_unix: float) -> float:
    try:
        if publish_time_unix is None:
            return 0.5
        now = datetime.now(timezone.utc).timestamp()
        age_h = max((now - float(publish_time_unix)) / 3600.0, 0)
        if age_h <= 24: return 1.0
        if age_h >= 72: return 0.0
        return 1.0 - ((age_h - 24) / (72 - 24))
    except Exception:
        return 0.5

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
# Apify fetch
# =========================
def apify_fetch(url, payload, token):
    params = {"token": token, "format": "json"}
    r = requests.post(url, params=params, json=payload, timeout=300)
    # لو أخطأ، نعرض رسالة الخطأ الحقيقية
    try:
        r.raise_for_status()
    except Exception as e:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:500]}") from e
    data = r.json()
    if isinstance(data, dict):
        # بعض الـActors يُرجع {items: [...]}، أو {...} آخر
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
# Normalize item into a consistent schema
# =========================
def normalize_item(it, sa_keywords):
    stats = it.get("stats") or it.get("statistics") or {}
    create_time = first_non_none(
        it.get("createTime"), it.get("create_time"), it.get("create_date"),
        it.get("timestamp"), it.get("timestampMs"), it.get("time"), default=None
    )
    publish_unix = to_unix_seconds(create_time)
    desc = first_non_none(it.get("desc"), it.get("title"), it.get("text"), it.get("caption"), default="")
    hashtags = it.get("hashtags") or it.get("tags") or []
    url = first_non_none(it.get("webVideoUrl"), it.get("videoUrl"), it.get("shareUrl"), default=None)
    author = first_non_none(it.get("authorName"), it.get("author"), it.get("uniqueId"), it.get("username"), default=None)

    # إذا stats فارغة، حاول خرط بعض المفاتيح المسطحة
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
# OpenAI summarize (اختياري)
# =========================
def openai_json_summarize(title: str, instructions: str, examples: list):
    if not OPENAI_API_KEY:
        return {"note": "Set OPENAI_API_KEY in Secrets to enable AI analysis."}
    ex_lines = []
    for v in examples[:8]:
        desc = (v.get("desc") or "")[:160]
        tags = ", ".join([f"#{t}" for t in (v.get("hashtags") or [])])[:120]
        ex_lines.append(f"- الوصف: {desc}\n  هاشتاغات: {tags}\n  مشاهدات: {v.get('views')}, ❤️ {v.get('likes')}, 💬 {v.get('comments')}")
    system_prompt = "أنت محلل ترند عربي متخصص في السوق السعودي."
    user_prompt = f"""{title}
{instructions}

أمثلة الفيديوهات:
{chr(10).join(ex_lines)}

أعِد الناتج بصيغة JSON فقط.
"""
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}
    body = {
        "model": "gpt-4o-mini",
        "temperature": 0.3,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]
    }
    resp = requests.post(url, headers=headers, json=body, timeout=60)
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    try:
        return json.loads(content)
    except Exception:
        return {"raw": content}

# =========================
# Streamlit UI
# =========================
st.set_page_config(page_title="TikTok SA Radar – Stable", layout="wide")
st.title("📊 TikTok Saudi Radar — Stable Build")

with st.sidebar:
    st.header("⚙️ الإعدادات")
    st.markdown("• اترك حقل الهاشتاغات فارغًا لتفعيل **الوضع التلقائي** (Trends → Saudi filter)\n• اكتب هاشتاغات لتفعيل **الوضع اليدوي**")
    seeds_text = st.text_area("هاشتاغات (اختياري — افصل بفواصل)", "")
    per_total = st.number_input("أقصى عدد عناصر", min_value=10, max_value=300, value=120, step=10)
    filter_mode = st.selectbox("Saudi Filter", ["Soft","Strict","Off"], index=0)
    custom_kw = st.text_input("كلمات سعودية مخصصة (اختياري، افصل بفواصل)", "")
    summarize_top = st.number_input("تلخيص AI لأفضل N مواضيع", 0, 10, 5)
    show_debug = st.toggle("إظهار لوحة التشخيص (Debug)", value=True)
    run_btn = st.button("🚀 تشغيل الآن")

if run_btn:
    if not APIFY_TOKEN:
        st.error("الرجاء ضبط APIFY_TOKEN في Secrets.")
        st.stop()

    hashtags = [s.strip().lstrip("#") for s in seeds_text.split(",") if s.strip()]
    auto_mode = (len(hashtags) == 0)

    sa_keywords = DEFAULT_SA_KEYWORDS.copy()
    if custom_kw.strip():
        sa_keywords += [k.strip().lower() for k in custom_kw.split(",") if k.strip()]

    # 1) جلب البيانات
    try:
        if auto_mode:
            items = fetch_trends_auto(max_items=int(per_total))
        else:
            items = fetch_scraper_by_hashtags(hashtags=hashtags, max_items=int(per_total))
    except Exception as e:
        st.error(f"فشل الجلب من Apify: {e}")
        st.stop()

    if not items:
        # Fallback: لو الترند ما رجّع شيء، جرّب بذور سعودية افتراضية
        if auto_mode:
            st.warning("الترند لم يرجّع عناصر. سنجرب بذور سعودية افتراضية.")
            try:
                items = fetch_scraper_by_hashtags(KSA_DEFAULT_SEEDS, max_items=int(per_total))
            except Exception as e:
                st.error(f"فشل الجلب حتى مع البذور الافتراضية: {e}")
                st.stop()

    if not items:
        st.warning("لا توجد نتائج من المصدر.")
        st.stop()

    # 2) تطبيع
    records_all = [normalize_item(it, sa_keywords) for it in items]

    # 3) فلترة السعودية في الوضع التلقائي فقط
    if auto_mode:
        used_mode = filter_mode
        filtered = [r for r in records_all if sa_pass(r["desc"], r["hashtags"], r["author"], filter_mode, sa_keywords)]
        # fallback تلقائي
        if not filtered and filter_mode == "Strict":
            filtered = [r for r in records_all if sa_pass(r["desc"], r["hashtags"], r["author"], "Soft", sa_keywords)]
            used_mode = "Soft"
        if not filtered:
            filtered = sorted(records_all, key=lambda x: (x["sa_score"], x["trend_heat"]), reverse=True)
            used_mode = "Off (ranked by sa_score)"
        df = pd.DataFrame(filtered)
        st.caption(f"Saudi Filter: **{used_mode}** | بعد الفلترة: {len(df)} من {len(records_all)} (Auto mode)")
    else:
        df = pd.DataFrame(records_all)
        st.caption(f"Manual mode. إجمالي العناصر: {len(df)}")

    if df.empty:
        st.warning("لا توجد عناصر بعد الفلترة. جرّب Soft أو Off أو أضف كلمات سعودية مخصصة.")
        if show_debug:
            with st.expander("Debug — Raw item (first)"):
                st.json(items[0] if items else {})
        st.stop()

    # 4) تبويبات العرض
    tab1, tab2, tab3, tab4 = st.tabs(["🔥 Trending Now", "📈 Rising Soon", "🧩 Topics", "🛠️ Debug"])

    with tab1:
        st.subheader("🔥 أعلى الفيديوهات حسب Trend Heat")
        top_trending = df.sort_values(["trend_heat","sa_score"], ascending=[False, False]).head(40)
        st.dataframe(
            top_trending[[
                "video_id","author","views","likes","comments","shares","er",
                "trend_heat","sa_score","topic_key","url","desc"
            ]],
            use_container_width=True
        )

    with tab2:
        st.subheader("📈 فيديوهات مرشّحة لتصبح ترند (Rising Soon)")
        rising = df.sort_values(["rising_score","sa_score"], ascending=[False, False]).head(40)
        st.dataframe(
            rising[[
                "video_id","author","views","likes","comments","shares","er",
                "rising_score","sa_score","topic_key","url","desc"
            ]],
            use_container_width=True
        )

    with tab3:
        st.subheader("🧩 تجميع المواضيع")
        topic_groups = df.groupby("topic_key", as_index=False).agg(
            topic_heat=("trend_heat", "sum"),
            rising_avg=("rising_score", "mean"),
            videos_count=("video_id", "count"),
            avg_er=("er", "mean"),
            avg_views=("views", "mean"),
            sa_sum=("sa_score","sum"),
        ).sort_values(["sa_sum","topic_heat","videos_count"], ascending=[False, False, False])
        st.dataframe(topic_groups, use_container_width=True)

    with tab4:
        if show_debug:
            st.write("**Raw item sample (first record’s raw dict):**")
            try:
                st.json(df.iloc[0]["raw"])
            except Exception:
                st.write("No raw sample available.")
            st.write("**Column coverage check:**")
            st.write(list(df.columns))
            st.write("**Record count:**", len(df))

    # تنزيل
    st.subheader("⬇️ تنزيل")
    st.download_button("Download videos.csv", df.drop(columns=["raw"]).to_csv(index=False).encode("utf-8"),
                       file_name="videos_sa.csv", mime="text/csv")
    st.download_button("Download topics.csv", 
                       topic_groups.to_csv(index=False).encode("utf-8"),
                       file_name="topics_sa.csv", mime="text/csv")

    st.success("تم التنفيذ ✔️")
else:
    st.info("اترك الهاشتاغات فارغة لتفعيل الوضع التلقائي (Trends → Saudi filter) أو اكتب هاشتاغات للوضع اليدوي. اختر Saudi Filter: Soft/Strict/Off. ولا تنس ضبط APIFY_TOKEN في Secrets.")
