import os, json, time, math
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
OPENAI_API_KEY = get_secret("OPENAI_API_KEY", "")
ACTOR_ID = "clockworks/tiktok-scraper"
RUN_SYNC_ITEMS_URL = f"https://api.apify.com/v2/acts/{ACTOR_ID.replace('/','~')}/run-sync-get-dataset-items"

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

# =========================
# Apify fetch
# =========================
def fetch_from_apify(hashtags, max_items=80, search_terms=None, profiles=None):
    if not APIFY_TOKEN:
        raise RuntimeError("APIFY_TOKEN is not set in Secrets.")
    params = {"token": APIFY_TOKEN, "format": "json"}
    payload = {"hashtags": hashtags or [], "search": search_terms or [], "profiles": profiles or [], "maxItems": int(max_items)}
    payload = {k: v for k, v in payload.items() if v}
    r = requests.post(RUN_SYNC_ITEMS_URL, params=params, json=payload, timeout=300)
    r.raise_for_status()
    items = r.json()
    if isinstance(items, dict):
        items = items.get("items", [])
    return items

# =========================
# OpenAI summarize
# =========================
def openai_json_summarize(title: str, instructions: str, examples: list):
    if not OPENAI_API_KEY:
        return {"note": "Set OPENAI_API_KEY in Secrets to enable AI analysis."}
    ex_lines = []
    for v in examples[:8]:
        desc = (v.get("desc") or v.get("text") or "")[:160]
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
    body = {"model": "gpt-4o-mini","temperature": 0.3,"messages":[{"role": "system", "content": system_prompt},{"role": "user", "content": user_prompt}]}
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
st.set_page_config(page_title="TikTok SA Radar – Trending & Rising", layout="wide")
st.title("📊 TikTok Saudi Radar — Trending Now & Rising Soon")

with st.sidebar:
    st.header("⚙️ الإعدادات")
    st.markdown("**Secrets المطلوبة:** `APIFY_TOKEN` (+ اختياريًا `OPENAI_API_KEY`).")
    seeds_text = st.text_area("هاشتاغات (افصل بفواصل)", "الرياض, مطاعم, عروض, جدة, تقنية")
    per_total = st.number_input("أقصى عدد عناصر", min_value=10, max_value=300, value=100, step=10)
    summarize_top = st.number_input("تلخيص AI لأفضل N مواضيع", 0, 10, 5)
    run_btn = st.button("🚀 تشغيل الآن")

if run_btn:
    hashtags = [s.strip().lstrip("#") for s in seeds_text.split(",") if s.strip()]
    with st.spinner("يجلب البيانات من Apify…"):
        try:
            items = fetch_from_apify(hashtags=hashtags, max_items=int(per_total))
        except Exception as e:
            st.error(f"فشل الجلب من Apify: {e}")
            st.stop()
    if not items:
        st.warning("لا توجد نتائج.")
        st.stop()

    records = []
    for it in items:
        stats = it.get("stats", {}) or {}
        create_time = it.get("createTime") or it.get("create_time") or it.get("create_date")
        publish_unix = to_unix_seconds(create_time)
        desc = it.get("desc") or it.get("text") or ""
        hashtags_list = it.get("hashtags") or []
        url = it.get("webVideoUrl") or it.get("videoUrl")
        author = it.get("authorName") or it.get("author") or it.get("uniqueId")
        heat = trend_heat(stats, publish_unix)
        rise = rising_score(stats, publish_unix)
        topic = simple_topic_key(desc, hashtags_list)
        records.append({
            "author": author, "desc": desc, "hashtags": hashtags_list, "url": url,
            "views": stats.get("playCount", 0),"likes": stats.get("diggCount", 0),
            "comments": stats.get("commentCount", 0),"shares": stats.get("shareCount", 0),
            "er": calc_er(stats),"trend_heat": heat,"rising_score": rise,"topic_key": topic
        })
    df = pd.DataFrame(records)
    tab1, tab2, tab3 = st.tabs(["🔥 Trending Now", "📈 Rising Soon", "🧩 Topics"])
    with tab1:
        st.dataframe(df.sort_values("trend_heat", ascending=False).head(40), use_container_width=True)
    with tab2:
        st.dataframe(df.sort_values("rising_score", ascending=False).head(40), use_container_width=True)
    with tab3:
        st.dataframe(df.groupby("topic_key", as_index=False).agg(
            avg_heat=("trend_heat","mean"), count=("author","count")), use_container_width=True)
else:
    st.info("أدخل الهاشتاغات واضغط **تشغيل الآن**. تأكد من ضبط APIFY_TOKEN في Secrets.")
