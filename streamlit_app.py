import os, json, math
import requests
import pandas as pd
import numpy as np
import streamlit as st
from datetime import datetime, timezone
from dateutil import parser as dtparser

# =========================
# Helpers: Secrets & Time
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
        return float(t)
    except Exception:
        pass
    try:
        dt = dtparser.parse(str(t))
        if not dt.tzinfo:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None

# =========================
# Config (from Secrets)
# =========================
APIFY_TOKEN = get_secret("APIFY_TOKEN", "")
OPENAI_API_KEY = get_secret("OPENAI_API_KEY", "")  # اختياري

SCRAPER_ACTOR_ID = "clockworks/tiktok-scraper"
TRENDS_ACTOR_ID  = "clockworks/tiktok-trends-scraper"

SCRAPER_URL = f"https://api.apify.com/v2/acts/{SCRAPER_ACTOR_ID.replace('/','~')}/run-sync-get-dataset-items"
TRENDS_URL  = f"https://api.apify.com/v2/acts/{TRENDS_ACTOR_ID.replace('/','~')}/run-sync-get-dataset-items"

DEFAULT_SA_KEYWORDS = [
    "saudi","ksa","riyadh","jeddah","makkah","madinah","khobar","dammam","qassim","tabuk","abha","hijaz","najd",
    "السعودية","السعودي","الرياض","جدة","مكة","المدينة","الشرقية","الخبر","الدمام","القصيم","تبوك","أبها","جازان","ينبع","نجران","حائل","عسير","الطايف","الطائف","الدرعية","كافد","البجيري"
]

# =========================
# Metrics / Scores
# =========================
def calc_er(stats: dict) -> float:
    views = max(int(stats.get("playCount", 0)), 1)
    likes = int(stats.get("diggCount", 0))
    comments = int(stats.get("commentCount", 0))
    shares = int(stats.get("shareCount", 0))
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
    views = int(stats.get("playCount", 0))
    views_norm = math.log10(views + 1) / 6.0
    er = calc_er(stats)
    rb = recency_boost(publish_unix)
    return 0.4 * views_norm + 0.4 * er + 0.2 * rb

def rising_score(stats: dict, publish_unix: float) -> float:
    views = int(stats.get("playCount", 0))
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

def is_sa_content(text: str, hashtags: list, author: str, mode: str, keywords: list) -> bool:
    """
    mode: 'Strict' (>=2 matches), 'Soft' (>=1 match), 'Off' (always True)
    """
    if mode == "Off":
        return True
    score = compute_sa_score(text, hashtags, author, keywords)
    if mode == "Strict":
        return score >= 2
    # Soft
    return score >= 1

# =========================
# Apify fetch
# =========================
def fetch_scraper_by_hashtags(hashtags, max_items=80):
    if not APIFY_TOKEN:
        raise RuntimeError("APIFY_TOKEN is not set in Secrets.")
    params = {"token": APIFY_TOKEN, "format": "json"}
    payload = {"hashtags": hashtags or [], "maxItems": int(max_items)}
    payload = {k: v for k, v in payload.items() if v}
    r = requests.post(SCRAPER_URL, params=params, json=payload, timeout=300)
    r.raise_for_status()
    items = r.json()
    if isinstance(items, dict):
        items = items.get("items", [])
    return items

def fetch_trends_auto(max_items=120):
    if not APIFY_TOKEN:
        raise RuntimeError("APIFY_TOKEN is not set in Secrets.")
    params = {"token": APIFY_TOKEN, "format": "json"}
    payload = {"maxItems": int(max_items)}
    r = requests.post(TRENDS_URL, params=params, json=payload, timeout=300)
    r.raise_for_status()
    items = r.json()
    if isinstance(items, dict):
        items = items.get("items", [])
    return items

# =========================
# OpenAI summarize (موضوع)
# =========================
def openai_json_summarize(title: str, instructions: str, examples: list):
    if not OPENAI_API_KEY:
        return {"note": "Set OPENAI_API_KEY in Secrets to enable AI analysis."}
    ex_lines = []
    for v in examples[:8]:
        desc = (v.get("desc") or v.get("title") or v.get("text") or "")[:160]
        tags = ", ".join([f"#{t}" for t in (v.get("hashtags") or [])])[:120]
        stats = v.get("stats", {})
        ex_lines.append(f"- الوصف: {desc}\n  هاشتاغات: {tags}\n  مشاهدات: {stats.get('playCount')}, ❤️ {stats.get('diggCount')}, 💬 {stats.get('commentCount')}")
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
st.set_page_config(page_title="TikTok SA Radar – Auto/Manual with Saudi Filter", layout="wide")
st.title("📊 TikTok Saudi Radar — Trending Now & Rising Soon")

with st.sidebar:
    st.header("⚙️ الإعدادات")
    st.markdown("• اترك حقل الهاشتاغات فارغًا لتفعيل **الوضع التلقائي** (Trends → Saudi filter)\n• اكتب هاشتاغات لتفعيل **الوضع اليدوي**")
    seeds_text = st.text_area("هاشتاغات (اختياري — افصل بفواصل)", "")
    per_total = st.number_input("أقصى عدد عناصر", min_value=10, max_value=300, value=120, step=10)
    filter_mode = st.selectbox("Saudi Filter", ["Strict","Soft","Off"], index=0)
    custom_kw = st.text_input("كلمات سعودية مخصصة (اختياري، افصل بفواصل)", "")
    summarize_top = st.number_input("تلخيص AI لأفضل N مواضيع", 0, 10, 5)
    run_btn = st.button("🚀 تشغيل الآن")

if run_btn:
    hashtags = [s.strip().lstrip("#") for s in seeds_text.split(",") if s.strip()]
    auto_mode = (len(hashtags) == 0)

    # تجميع قائمة الكلمات
    sa_keywords = DEFAULT_SA_KEYWORDS.copy()
    if custom_kw.strip():
        sa_keywords += [k.strip().lower() for k in custom_kw.split(",") if k.strip()]

    # جلب البيانات
    with st.spinner("يجلب البيانات من Apify…"):
        try:
            if auto_mode:
                items = fetch_trends_auto(max_items=int(per_total))
            else:
                items = fetch_scraper_by_hashtags(hashtags=hashtags, max_items=int(per_total))
        except Exception as e:
            st.error(f"فشل الجلب من Apify: {e}")
            st.stop()

    if not items:
        st.warning("لا توجد نتائج من المصدر.")
        st.stop()

    # تطبيع وتحضير
    def build_record(it):
        stats = it.get("stats", {}) or {}
        create_time = it.get("createTime") or it.get("create_time") or it.get("create_date")
        publish_unix = to_unix_seconds(create_time)
        desc = it.get("desc") or it.get("title") or it.get("text") or ""
        hashtags_list = it.get("hashtags") or []
        url = it.get("webVideoUrl") or it.get("videoUrl")
        author = it.get("authorName") or it.get("author") or it.get("uniqueId")
        heat = trend_heat(stats, publish_unix)
        rise = rising_score(stats, publish_unix)
        topic = simple_topic_key(desc, hashtags_list)
        sa_score = compute_sa_score(desc, hashtags_list, author, sa_keywords)
        return {
            "video_id": it.get("id") or it.get("awemeId") or it.get("videoId"),
            "author": author,
            "desc": desc,
            "hashtags": hashtags_list,
            "url": url,
            "views": stats.get("playCount", 0),
            "likes": stats.get("diggCount", 0),
            "comments": stats.get("commentCount", 0),
            "shares": stats.get("shareCount", 0),
            "publish_time": create_time,
            "publish_unix": publish_unix,
            "er": calc_er(stats),
            "trend_heat": heat,
            "rising_score": rise,
            "topic_key": topic,
            "sa_score": sa_score,
            "mode": "AUTO" if auto_mode else "MANUAL"
        }

    # 1) تطبيق الفلترة حسب الاختيار
    all_records = [build_record(it) for it in items]

    if auto_mode:
        filtered = [r for r in all_records if is_sa_content(r["desc"], r["hashtags"], r["author"], filter_mode, sa_keywords)]
        used_mode = filter_mode
        # 2) fallback: لو صارم ولم يجد شيئًا → Soft → Off
        if not filtered and filter_mode == "Strict":
            filtered = [r for r in all_records if is_sa_content(r["desc"], r["hashtags"], r["author"], "Soft", sa_keywords)]
            used_mode = "Soft"
        if not filtered and used_mode in ["Strict","Soft"]:
            # اعرض بدون فلترة لكن رتب حسب sa_score لتقريب السعودي
            filtered = sorted(all_records, key=lambda x: (x["sa_score"], x["trend_heat"]), reverse=True)
            used_mode = "Off (ranked by sa_score)"
        df = pd.DataFrame(filtered)
        st.caption(f"Saudi Filter mode used: **{used_mode}** | إجمالي بعد الفلترة: {len(df)} من {len(all_records)}")
    else:
        # الوضع اليدوي: لا حاجة لفلترة السعودية
        df = pd.DataFrame(all_records)
        st.caption(f"Manual mode. إجمالي العناصر: {len(df)}")

    if df.empty:
        st.warning("لا توجد عناصر بعد الفلترة. جرّب Soft أو Off أو أضف كلمات سعودية مخصصة.")
        st.stop()

    # تبويبات العرض
    tab1, tab2, tab3 = st.tabs(["🔥 Trending Now", "📈 Rising Soon", "🧩 Topics"])

    with tab1:
        st.subheader("🔥 أعلى الفيديوهات حسب Trend Heat")
        top_trending = df.sort_values(["trend_heat","sa_score"], ascending=[False, False]).head(40)
        st.dataframe(
            top_trending[[
                "video_id","author","views","likes","comments","shares","er",
                "trend_heat","sa_score","topic_key","mode","url","desc"
            ]],
            use_container_width=True
        )

    with tab2:
        st.subheader("📈 فيديوهات مرشّحة لتصبح ترند (Rising Soon)")
        rising = df.sort_values(["rising_score","sa_score"], ascending=[False, False]).head(40)
        st.dataframe(
            rising[[
                "video_id","author","views","likes","comments","shares","er",
                "rising_score","sa_score","topic_key","mode","url","desc"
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

        if summarize_top and OPENAI_API_KEY:
            st.markdown("### 🤖 تلخيص الذكاء الاصطناعي لأفضل المواضيع")
            top_topics = topic_groups.head(int(summarize_top))["topic_key"].tolist()
            cols = st.columns(min(3, len(top_topics)) or 1)
            for i, tk in enumerate(top_topics):
                examples = df[df["topic_key"] == tk]\
                    .sort_values(["trend_heat","sa_score"], ascending=[False, False])\
                    .head(5).to_dict("records")
                ai = openai_json_summarize(
                    title=f'تحليل موضوع TikTok: "{tk}"',
                    instructions=("لخّص الموضوع بسطرين، صنّفه بفئة واحدة (مطاعم/ترفيه/تقنية/خصومات/تعليم/رياضة/أخرى)، "
                                  "اقترح 5 هاشتاغات عربية مناسبة، 3 Hooks لأول 3 ثوانٍ، وCTA واحد مناسب للسعودية."),
                    examples=examples
                )
                with cols[i % len(cols)]:
                    st.markdown(f"#### #{tk}")
                    st.write(f"Videos: {len(examples)} | Topic Heat: {sum([x.get('trend_heat',0) for x in examples]):.3f}")
                    st.json(ai)

    st.subheader("⬇️ تنزيل")
    st.download_button(
        "Download videos.csv",
        df.to_csv(index=False).encode("utf-8"),
        file_name="videos_sa.csv",
        mime="text/csv"
    )
    st.download_button(
        "Download topics.csv",
        topic_groups.to_csv(index=False).encode("utf-8"),
        file_name="topics_sa.csv",
        mime="text/csv"
    )

    st.success("تم التنفيذ ✔️")
else:
    st.info("اترك الهاشتاغات فارغة لتفعيل الوضع التلقائي (Trends → Saudi filter) أو اكتب هاشتاغات للوضع اليدوي. اختر Saudi Filter: Strict/Soft/Off. ولا تنس ضبط APIFY_TOKEN في Secrets.")
