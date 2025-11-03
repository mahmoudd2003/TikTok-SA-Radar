import os, json, time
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
    except:
        try:
            dt = dtparser.parse(str(t))
            return dt.replace(tzinfo=timezone.utc).timestamp()
        except:
            return None

# =========================
# Config (from Secrets)
# =========================
APIFY_TOKEN = get_secret("APIFY_TOKEN", "")
OPENAI_API_KEY = get_secret("OPENAI_API_KEY", "")

ACTOR_ID = "clockworks/tiktok-scraper"
RUN_SYNC_ITEMS_URL = f"https://api.apify.com/v2/acts/{ACTOR_ID.replace('/','~')}/run-sync-get-dataset-items"

# =========================
# Features / Scores
# =========================
def calc_er(row):
    views = max(int(row.get("stats", {}).get("playCount", 0)), 1)
    likes = int(row.get("stats", {}).get("diggCount", 0))
    comments = int(row.get("stats", {}).get("commentCount", 0))
    shares = int(row.get("stats", {}).get("shareCount", 0))
    return (likes + comments + shares) / views

def recency_boost(publish_time_unix):
    try:
        if publish_time_unix is None:
            return 0.5
        now = datetime.now(timezone.utc).timestamp()
        age_h = max((now - float(publish_time_unix)) / 3600.0, 0)
        if age_h <= 24: return 1.0
        if age_h >= 72: return 0.0
        return 1.0 - ((age_h - 24) / (72 - 24))
    except:
        return 0.5

def heat_score(er, views, publish_unix):
    views_norm = np.log10(int(views) + 1) / 6.0
    rb = recency_boost(publish_unix)
    return 0.4*views_norm + 0.4*er + 0.2*rb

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
def fetch_from_apify(hashtags, max_items=50, search_terms=None, profiles=None):
    """
    Calls run-sync-get-dataset-items. Returns a list[dict].
    You can pass hashtags/search_terms/profiles; actor will pick what it supports.
    """
    if not APIFY_TOKEN:
        raise RuntimeError("APIFY_TOKEN is not set in Secrets.")

    params = {"token": APIFY_TOKEN, "format": "json"}
    payload = {
        # Actor input schema (common fields). Keep minimal & safe:
        "hashtags": hashtags or [],
        "search": search_terms or [],
        "profiles": profiles or [],
        "maxItems": int(max_items),
    }
    # Remove empty keys to avoid actor ignoring real inputs
    payload = {k: v for k, v in payload.items() if v}

    r = requests.post(RUN_SYNC_ITEMS_URL, params=params, json=payload, timeout=300)
    r.raise_for_status()
    items = r.json()
    if isinstance(items, dict):
        # Some actors return {"items":[...]} – normalize
        items = items.get("items", [])
    return items

# =========================
# OpenAI summarize (topic)
# =========================
def summarize_topic_openai(topic_key, examples):
    if not OPENAI_API_KEY:
        return {"note": "Set OPENAI_API_KEY in Secrets to enable AI summaries."}
    ex_lines = []
    for v in examples[:5]:
        desc = (v.get("desc") or "")[:140]
        tags = ", ".join([f"#{t}" for t in (v.get("hashtags") or [])])[:100]
        stats = v.get("stats", {})
        ex_lines.append(f"- الوصف: {desc}\n  هاشتاغات: {tags}\n  مشاهدات: {stats.get('playCount')}, إعجابات: {stats.get('diggCount')}")
    system_prompt = "أنت خبير ترند وتسويق عربي للسوق السعودي."
    user_prompt = f"""هذا موضوع على تيك توك: "{topic_key}"
هذه أمثلة فيديوهات تتبعه:
{chr(10).join(ex_lines)}

المطلوب:
1) لخص الموضوع بسطرين عربيين.
2) صنّفه ضمن فئة واحدة من: (مطاعم/ترفيه/تقنية/خصومات/تعليم/رياضة/أخرى)
3) اقترح 5 هاشتاغات عربية مناسبة.
4) اقترح 3 Hooks لأول 3 ثوانٍ.
5) اقترح CTA مناسب للسوق السعودي.
أعِد الناتج بصيغة JSON بالمفاتيح: summary, category, hashtags, hooks, cta.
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
st.set_page_config(page_title="TikTok SA Radar – Apify + OpenAI", layout="wide")
st.title("📊 TikTok Saudi Radar — Apify + OpenAI (MVP)")

with st.sidebar:
    st.header("⚙️ الإعدادات")
    st.markdown("**Secrets المطلوبة:** `APIFY_TOKEN` (+ اختياريًا `OPENAI_API_KEY`).")
    seeds_text = st.text_area("هاشتاغات (افصل بفواصل)", "الرياض, عروض, مطاعم, جدة, تقنية")
    search_text = st.text_input("بحث (اختياري، افصل بفواصل)", "")
    profiles_text = st.text_input("حسابات (اختياري، @username افصل بفواصل)", "")
    per_total = st.number_input("أقصى عدد عناصر", min_value=10, max_value=300, value=80, step=10)
    summarize_top = st.number_input("تلخيص AI لأفضل N مواضيع", 0, 10, 5)
    run_btn = st.button("🚀 تشغيل الآن")

if run_btn:
    hashtags = [s.strip().lstrip("#") for s in seeds_text.split(",") if s.strip()]
    search_terms = [s.strip() for s in search_text.split(",") if s.strip()]
    profiles = [s.strip().lstrip("@") for s in profiles_text.split(",") if s.strip()]

    with st.spinner("يجلب البيانات من Apify…"):
        try:
            items = fetch_from_apify(hashtags=hashtags, max_items=int(per_total),
                                     search_terms=search_terms, profiles=profiles)
        except Exception as e:
            st.error(f"فشل الجلب من Apify: {e}")
            st.stop()

    if not items:
        st.warning("لا توجد نتائج.")
        st.stop()

    # Normalize to DataFrame
    recs = []
    for it in items:
        # Common fields seen in clockworks/tiktok-scraper
        stats = it.get("stats", {}) or {}
        create_time = it.get("createTime") or it.get("create_time") or it.get("create_date")
        publish_unix = to_unix_seconds(create_time)
        er = calc_er(it)
        views = stats.get("playCount", 0)
        heat = heat_score(er, views, publish_unix)
        topic = simple_topic_key(it.get("desc"), it.get("hashtags"))
        recs.append({
            "video_id": it.get("id") or it.get("awemeId") or it.get("videoId"),
            "author": it.get("authorName") or it.get("author") or it.get("uniqueId"),
            "desc": it.get("desc") or it.get("text") or "",
            "hashtags": it.get("hashtags") or [],
            "url": it.get("webVideoUrl") or it.get("videoUrl"),
            "views": views,
            "likes": stats.get("diggCount", 0),
            "comments": stats.get("commentCount", 0),
            "shares": stats.get("shareCount", 0),
            "publish_time": create_time,
            "publish_unix": publish_unix,
            "er": er,
            "heat": heat,
            "topic_key": topic
        })
    df = pd.DataFrame(recs)

    st.subheader("🔥 أعلى الفيديوهات (Heat)")
    st.dataframe(
        df.sort_values("heat", ascending=False).head(40)[
            ["video_id","author","views","likes","comments","shares","er","heat","topic_key","url","desc"]
        ],
        use_container_width=True
    )

    st.subheader("🧩 المواضيع")
    topic_groups = df.groupby("topic_key", as_index=False).agg(
        topic_heat=("heat","sum"),
        videos_count=("video_id","count"),
        avg_er=("er","mean"),
        avg_views=("views","mean"),
    ).sort_values(["topic_heat","videos_count"], ascending=[False, False])
    st.dataframe(topic_groups, use_container_width=True)

    if summarize_top and OPENAI_API_KEY:
        st.subheader("🤖 تلخيص الذكاء الاصطناعي لأفضل المواضيع")
        top_topics = topic_groups.head(int(summarize_top))["topic_key"].tolist()
        cols = st.columns(min(3, len(top_topics)) or 1)
        for i, tk in enumerate(top_topics):
            examples = df[df["topic_key"] == tk].sort_values("heat", ascending=False).head(5).to_dict("records")
            ai = summarize_topic_openai(tk, examples)
            with cols[i % len(cols)]:
                st.markdown(f"### #{tk}")
                st.write(f"Videos: {len(examples)} | Topic Heat: {sum([x['heat'] for x in examples]):.3f}")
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
    st.info("أدخل الهاشتاغات واضغط **تشغيل**. تأكد من ضبط APIFY_TOKEN في Secrets. (OPENAI_API_KEY اختياري للتلخيص).")

st.markdown("---")
st.caption("ملاحظة: اجعل maxItems معقولًا (< 120) لتجنّب مهلة 300 ثانية في run-sync-get-dataset-items.")
