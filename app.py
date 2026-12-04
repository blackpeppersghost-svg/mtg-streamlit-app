import io
import json
import re
import urllib.request
from typing import List, Optional

import pandas as pd
import streamlit as st
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

st.set_page_config(page_title="MTG Deckbuilder", layout="centered")

# --- クリーンなライトテーマ用カスタムCSS ---
st.markdown("""
<style>
button[kind="primary"] {
    box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
    transition: all 0.2s ease-in-out;
}
button[kind="primary"]:hover {
    box-shadow: 0 6px 12px rgba(0, 0, 0, 0.15);
    transform: translateY(-2px);
}
[data-testid="stMetricValue"] {
    font-weight: 700;
    font-size: 2.2rem !important;
    color: #111111;
}
[data-testid="stExpander"] {
    border-color: #E6E9EF;
    background-color: #FFFFFF;
    border-radius: 8px;
    box-shadow: 0 2px 4px rgba(0, 0, 0, 0.05);
}
[data-testid="stVegaLiteChart"] {
    background-color: transparent;
}
</style>
""", unsafe_allow_html=True)

# ==========================================
# 1. ファイルIDの管理辞書（JSONL形式）
# ==========================================
FILE_IDS = {
    "Standard": "1c3JpMSg0K2rgGS6IuVHTu5XUSviwljRr",
    "Pioneer": "1unxrfCvzV9Jn2g51YWuZo5YW-Vtc9up-",
    "Modern": "1lGTkextbokJXwSOIPiOVg4WYLLp_g_kT",
}

EXPECTED_COLS = [
    "name", "mana cost", "mana value", "colors", "type",
    "p/t", "loyalty", "text", "format status", "image url"
]

FALLBACK_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
]

WUBRG_ORDER = ["W", "U", "B", "R", "G"]


# ==========================================
# 2. データの読み込み・カード名解決・連携データ生成
# ==========================================
@st.cache_data
def load_data(format_name: str) -> pd.DataFrame:
    file_id = FILE_IDS.get(format_name, "")
    if not file_id:
        return pd.DataFrame(columns=EXPECTED_COLS + ["name_lower", "front_name_lower"])

    try:
        download_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
        req = urllib.request.Request(download_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as response:
            raw_text = response.read().decode("utf-8")
        df = pd.read_json(io.StringIO(raw_text), lines=True)
    except Exception as e:
        st.error(f"カードデータの読み込みに失敗しました ({format_name}): {e}")
        return pd.DataFrame(columns=EXPECTED_COLS + ["name_lower", "front_name_lower"])

    df.columns = df.columns.str.strip().str.lower()

    for col in EXPECTED_COLS:
        if col not in df.columns:
            df[col] = ""

    str_cols = ["name", "mana cost", "colors", "type", "p/t", "loyalty", "text", "format status", "image url"]
    for col in str_cols:
        df[col] = df[col].fillna("").astype(str).str.strip()

    df["mana value"] = pd.to_numeric(df["mana value"], errors="coerce").fillna(0)

    df = df.drop_duplicates(subset=["name"], keep="first").reset_index(drop=True)
    df["name_lower"] = df["name"].str.lower()
    df["front_name_lower"] = df["name_lower"].str.split(" // ").str[0]
    return df


def resolve_card_name(raw_name: str, df: pd.DataFrame):
    """入力されたカード名からDB上の正式名を取得（大文字小文字・両面カード対応）"""
    if df.empty or not raw_name:
        return None
    q = raw_name.strip().lower()

    exact = df[df["name_lower"] == q]
    if not exact.empty:
        return exact.iloc[0]["name"]

    front = df[df["front_name_lower"] == q]
    if not front.empty:
        return front.iloc[0]["name"]

    return None


def build_deck_payload(deck_details: pd.DataFrame) -> list:
    """Gemini診断に渡す1デッキ分の構造化データを作成"""
    payload = []
    for _, row in deck_details.iterrows():
        payload.append({
            "board": str(row.get("board", "main")),
            "count": int(row.get("count", 1)),
            "name": str(row.get("name", "")),
            "mana_cost": str(row.get("mana cost", "")),
            "mana_value": float(row.get("mana value", 0)),
            "colors": str(row.get("colors", "")),
            "type": str(row.get("type", "")),
            "pt": str(row.get("p/t", "")),
            "loyalty": str(row.get("loyalty", "")),
            "format_status": str(row.get("format status", "")),
            "text": str(row.get("text", "")),
        })
    return payload


def detect_deck_colors(deck_details: pd.DataFrame) -> list[str]:
    """現在のデッキに含まれている色（W/U/B/R/G）を自動抽出"""
    found = set()
    if "colors" in deck_details.columns:
        for c_str in deck_details["colors"].dropna().astype(str):
            for c in c_str.split(","):
                c = c.strip().upper()
                if c in WUBRG_ORDER:
                    found.add(c)
    return [c for c in WUBRG_ORDER if c in found]


def build_lightweight_pool_csv(
    df: pd.DataFrame,
    target_colors: list[str],
    exclude_ub: bool = True,
    exclude_banned: bool = True,
    filter_offcolor_lands: bool = True,
    strip_reminder: bool = True,
) -> tuple[str, int]:
    """チャット添付用の超軽量CSV（トークン最小化版）を生成"""
    filtered = df.copy()

    if exclude_banned:
        filtered = filtered[filtered["format status"].str.lower() != "banned"]
    if exclude_ub:
        filtered = filtered[filtered["format status"].str.lower() != "universes beyond"]

    allowed = {c.upper() for c in target_colors}

    def row_matches(row) -> bool:
        color_str = str(row["colors"]).strip()
        type_str = str(row["type"]).lower()
        text_str = str(row["text"])

        if color_str:
            card_colors = {c.strip().upper() for c in color_str.split(",") if c.strip()}
            return card_colors.issubset(allowed)

        if "land" in type_str:
            if not filter_offcolor_lands or not allowed:
                return True
            mana_symbols = set(re.findall(r"\{([WUBRG])\}", text_str))
            if not mana_symbols:
                return True
            return mana_symbols.issubset(allowed)

        return True

    if allowed:
        filtered = filtered[filtered.apply(row_matches, axis=1)]

    filtered = filtered.sort_values(by=["mana value", "name"]).reset_index(drop=True)

    rows = []
    for _, row in filtered.iterrows():
        text = row["text"]
        if strip_reminder and text:
            # 括弧内のリマインダーテキストを除去してトークンを大幅削減
            text = re.sub(r"\s*\([^()]*\)", "", text)
        # 改行を " / " に置換して1行1カードに圧縮
        text = re.sub(r"\s*\n+\s*", " / ", text).strip()

        # P/Tと初期忠誠度を1列に統合して列数（カンマ）を削減
        stat = row["p/t"] if row["p/t"] else (f"L:{row['loyalty']}" if row["loyalty"] else "")

        rows.append({
            "Name": row["name"],
            "Cost": row["mana cost"],
            "MV": int(row["mana value"]) if float(row["mana value"]).is_integer() else float(row["mana value"]),
            "Type": row["type"],
            "Stat": stat,
            "Text": text,
        })

    out_df = pd.DataFrame(rows, columns=["Name", "Cost", "MV", "Type", "Stat", "Text"])
    csv_text = out_df.to_csv(index=False)
    return csv_text, len(rows)


# ==========================================
# Gemini API 出力スキーマ & 診断・検索ロジック
# ==========================================
class SearchSpec(BaseModel):
    reason: str = Field(description="この枠を補強すべき理由（日本語）")
    colors: List[str] = Field(description="推奨する色 (例: ['W', 'B']。無色のみなら空リスト)")
    max_cmc: Optional[int] = Field(default=None, description="推奨する最大マナ総量")
    card_type: Optional[str] = Field(default=None, description="推奨する英語カードタイプ (例: Instant, Sorcery, Creature, Enchantment, Artifact)")
    keywords: List[str] = Field(description="オラクルテキストに含まれていてほしい英語キーワード (例: ['exile', 'destroy', 'graveyard', 'draw'])")


class CutCandidate(BaseModel):
    card_name: str = Field(description="デッキ内の抜く・減らす候補のカード名")
    reason: str = Field(description="抜く・枚数を減らすべき理由（日本語）")


class DeckDiagnosis(BaseModel):
    summary: str = Field(description="デッキの全体評価・アーキタイプ分析（日本語）")
    strengths: List[str] = Field(description="デッキの強み（日本語）")
    weaknesses: List[str] = Field(description="弱点・マナカーブの課題・苦手なマッチアップ（日本語）")
    cut_candidates: List[CutCandidate] = Field(description="入れ替え候補（抜く枠）")
    search_specs: List[SearchSpec] = Field(description="補強すべきカードのスペック要件（具体的なカード名は絶対に含めない）")


def diagnose_deck_with_gemini(
    deck_payload: list,
    stats: dict,
    model_name: str,
    format_name: str,
    user_note: str = "",
) -> tuple[DeckDiagnosis, str]:
    client = genai.Client(
        api_key=st.secrets["GEMINI_API_KEY"],
        http_options=types.HttpOptions(timeout=25_000),
    )

    system_instruction = """
あなたはMTG（マジック：ザ・ギャザリング）の熟練デッキビルダー兼アナリストです。
以下のルールを厳守してデッキを診断してください。
1. 渡されたデッキデータ（カードテキスト・枚数・集計値）のみを事実として扱うこと。
2. 抽象的な一般論だけで終わらせず、必ずデッキ内の具体的なカード名を挙げて「どのカードとどのカードの役割が被っているか／噛み合っていないか」を指摘すること。
3. 補強枠の提案（search_specs）において、具体的なカード名は絶対に挙げないこと。代わりに、必要な色（W/U/B/R/G）・最大マナ総量・英語のカードタイプ・オラクルテキストの英語キーワードのみを出力すること。
4. 診断コメントや理由は日本語で簡潔かつ鋭く記述すること。
"""

    prompt = f"""
対象フォーマット: {format_name}
ユーザーからの補足・相談内容: {user_note if user_note.strip() else "特になし（総合的に診断してほしい）"}

【デッキ集計データ】
{json.dumps(stats, ensure_ascii=False, indent=2)}

【採用カード一覧】
{json.dumps(deck_payload, ensure_ascii=False, indent=2)}
"""

    if model_name in FALLBACK_MODELS:
        try_models = FALLBACK_MODELS[FALLBACK_MODELS.index(model_name):]
    else:
        try_models = [model_name] + FALLBACK_MODELS

    last_error = None
    for m in try_models:
        try:
            response = client.models.generate_content(
                model=m,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    response_schema=DeckDiagnosis,
                    temperature=0.2,
                ),
            )
            return DeckDiagnosis.model_validate_json(response.text), m
        except Exception as e:
            last_error = e
            err_str = str(e)
            if any(code in err_str for code in ["503", "429", "504", "UNAVAILABLE", "DEADLINE_EXCEEDED", "timeout", "Timeout"]):
                continue
            raise

    raise last_error


def filter_card_pool_by_spec(
    df: pd.DataFrame,
    spec: SearchSpec,
    exclude_ub: bool = True,
    exclude_banned: bool = True,
) -> pd.DataFrame:
    """SearchSpecを使って最新DBを絞り込む"""
    filtered = df.copy()

    if exclude_banned:
        filtered = filtered[filtered["format status"].str.lower() != "banned"]
    if exclude_ub:
        filtered = filtered[filtered["format status"].str.lower() != "universes beyond"]

    if spec.max_cmc is not None:
        filtered = filtered[filtered["mana value"] <= spec.max_cmc]

    if spec.card_type:
        filtered = filtered[filtered["type"].str.contains(re.escape(spec.card_type), case=False, na=False)]

    if spec.colors:
        allowed = {c.upper() for c in spec.colors}
        def fits_colors(color_str):
            if not color_str:
                return True
            card_colors = {c.strip().upper() for c in color_str.split(",") if c.strip()}
            return card_colors.issubset(allowed)
        filtered = filtered[filtered["colors"].apply(fits_colors)]

    if spec.keywords:
        kw_pattern = "|".join(re.escape(k) for k in spec.keywords if k.strip())
        if kw_pattern:
            filtered = filtered[filtered["text"].str.contains(kw_pattern, case=False, na=False)]

    return filtered.sort_values(by=["mana value", "name"]).reset_index(drop=True)


# ==========================================
# カード詳細プレビューの共通表示関数
# ==========================================
def render_card_details(card_row):
    def get_val(col_name):
        if col_name in card_row.index and pd.notna(card_row[col_name]) and str(card_row[col_name]).strip():
            return str(card_row[col_name]).strip()
        return None

    image_url = get_val("image url")
    cost_val = get_val("mana cost")
    cmc_val = card_row["mana value"] if "mana value" in card_row.index and pd.notna(card_row["mana value"]) else None
    type_val = get_val("type")
    pt_val = get_val("p/t")
    loyalty_val = get_val("loyalty")
    status_val = get_val("format status")
    text_val = get_val("text")

    if image_url:
        col_img, col_info = st.columns([1, 2])
        with col_img:
            st.image(image_url, use_container_width=True)
        container = col_info
    else:
        container = st.container()

    with container:
        meta_items = []
        if cost_val:
            meta_items.append(f"**マナコスト:** `{cost_val}`")
        if cmc_val is not None:
            meta_items.append(f"**マナ総量:** {int(float(cmc_val))}")
        if type_val:
            meta_items.append(f"**タイプ:** {type_val}")
        if pt_val:
            meta_items.append(f"**P/T:** {pt_val}")
        if loyalty_val:
            meta_items.append(f"**初期忠誠度:** {loyalty_val}")
        if status_val:
            meta_items.append(f"**ステータス:** `{status_val}`")

        if meta_items:
            st.markdown("  \n".join(meta_items))

        if text_val:
            st.info(text_val.replace("\n", "  \n"))
        else:
            st.caption("（効果テキストなし）")


# ==========================================
# 3. アプリケーションの状態管理
# ==========================================
if "deck" not in st.session_state:
    st.session_state.deck = []

if "pending_format" not in st.session_state:
    st.session_state.pending_format = None

if "current_format" not in st.session_state:
    st.session_state.current_format = "Standard"

if "pending_clear_search" not in st.session_state:
    st.session_state.pending_clear_search = False

if "not_found_cards" not in st.session_state:
    st.session_state.not_found_cards = []

if st.session_state.pending_format:
    st.session_state.current_format = st.session_state.pending_format
    st.session_state.pending_format = None

if st.session_state.pending_clear_search:
    if "search_query" in st.session_state:
        st.session_state.search_query = ""
    st.session_state.pending_clear_search = False


def clear_ai_states():
    for key in ["diagnosis", "used_model", "active_spec", "chat_specs", "active_chat_spec"]:
        st.session_state.pop(key, None)


def clear_deck_on_format_change():
    st.session_state.pending_clear_search = True
    if st.session_state.get("skip_clear"):
        st.session_state.skip_clear = False
        return
    st.session_state.deck = []
    st.session_state.not_found_cards = []
    clear_ai_states()
    st.session_state.current_format = st.session_state.format_selector
    st.toast("フォーマットが変更されたため、デッキをリセットしました。", icon="🔄")


st.title("MTG Deckbuilder")

# ==========================================
# 4. フォーマット選択UI
# ==========================================
format_options = ["Standard", "Pioneer", "Modern"]
default_index = format_options.index(st.session_state.current_format)

selected_format = st.selectbox(
    "フォーマットを選択",
    format_options,
    index=default_index,
    key="format_selector",
    on_change=clear_deck_on_format_change,
)

df = load_data(selected_format)

# ==========================================
# 5. 検索・追加エリア（画像＆テキストプレビュー対応）
# ==========================================
st.header("🔍 カード検索")

if df.empty:
    st.warning("このフォーマットのカードデータが設定されていません。")
else:
    search_input = st.text_input("カード名を入力", key="search_query")

    if search_input:
        results = df[df["name"].str.contains(search_input, case=False, na=False)]
        if not results.empty:
            selected_card = st.selectbox("検索結果", results["name"].tolist())
            selected_row = results[results["name"] == selected_card].iloc[0]

            with st.expander(f"📖 {selected_card} の詳細・効果を確認", expanded=True):
                render_card_details(selected_row)

            type_val = str(selected_row["type"]).lower()
            is_basic_land = "basic" in type_val and "land" in type_val
            max_copies = 99 if is_basic_land else 4

            col1, col2, col3 = st.columns([2, 1, 1])
            with col1:
                add_count = st.number_input("枚数", min_value=1, max_value=max_copies, value=1)
            with col2:
                st.write("")
                st.write("")
                if st.button("メイン追加", use_container_width=True):
                    st.session_state.deck.append({"name": selected_card, "count": add_count, "board": "main"})
                    st.session_state.pending_clear_search = True
                    st.toast(f"メインに {selected_card} を追加しました", icon="✅")
                    st.rerun()
            with col3:
                st.write("")
                st.write("")
                if st.button("サイド追加", use_container_width=True):
                    st.session_state.deck.append({"name": selected_card, "count": add_count, "board": "side"})
                    st.session_state.pending_clear_search = True
                    st.toast(f"サイドに {selected_card} を追加しました", icon="✅")
                    st.rerun()
        else:
            st.warning("見つかりません")

st.divider()

# ==========================================
# 6. デッキダッシュボードエリア
# ==========================================
st.header("📊 ダッシュボード")
deck_df = pd.DataFrame(st.session_state.deck)

if not deck_df.empty and "board" not in deck_df.columns:
    deck_df["board"] = "main"

if not deck_df.empty:
    deck_details = pd.merge(deck_df, df, on="name", how="left")
    deck_details = deck_details.groupby(["name", "board"]).first().reset_index()

    counts = deck_df.groupby(["name", "board"])["count"].sum().reset_index()
    deck_details = pd.merge(deck_details.drop(columns=["count"]), counts, on=["name", "board"])

    deck_details["sort_cmc"] = pd.to_numeric(deck_details["mana value"], errors="coerce").fillna(0)
    deck_details = deck_details.sort_values(by=["sort_cmc", "name"]).reset_index(drop=True)

    deck_details["category"] = "other"
    type_str = deck_details["type"].fillna("").astype(str).str.lower()
    deck_details.loc[type_str.str.contains("creature"), "category"] = "creature"
    deck_details.loc[type_str.str.contains("land"), "category"] = "land"

    main_df = deck_details[deck_details["board"] == "main"]
    side_df = deck_details[deck_details["board"] == "side"]

    # --- デッキ適正（バリデーション）チェック ---
    st.subheader("⚖️ デッキ適正チェック")
    main_count = main_df["count"].sum() if not main_df.empty else 0
    side_count = side_df["count"].sum() if not side_df.empty else 0

    deck_details["is_basic"] = deck_details["type"].fillna("").astype(str).str.lower().apply(
        lambda x: "basic" in x and "land" in x
    )
    totals = deck_details.groupby(["name", "is_basic"])["count"].sum().reset_index()
    over_limit = totals[(~totals["is_basic"]) & (totals["count"] > 4)]["name"].tolist()

    if main_count > 0 and main_count < 60:
        st.warning(f"⚠️ メインボードが60枚未満です（現在 {main_count}枚）")
    elif side_count > 15:
        st.warning(f"⚠️ サイドボードが15枚を超えています（現在 {side_count}枚）")
    elif over_limit:
        st.error(f"🚫 同名カードの4枚制限を超えています: {', '.join(over_limit)}")
    else:
        st.success("✅ デッキはリーガル（適正）です！")

    # --- KPIとマナカーブ（メインボードのみ集計） ---
    total_lands = main_df.loc[main_df["category"] == "land", "count"].sum() if not main_df.empty else 0
    total_spells = main_count - total_lands

    spells_df = main_df[main_df["category"] != "land"].copy() if not main_df.empty else pd.DataFrame()
    if total_spells > 0 and not spells_df.empty:
        spells_df["mana value"] = pd.to_numeric(spells_df["mana value"], errors="coerce").fillna(0)
        avg_cmc = (spells_df["mana value"] * spells_df["count"]).sum() / total_spells
    else:
        avg_cmc = 0.0

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("メイン枚数", int(main_count))
    col2.metric("土地", int(total_lands))
    col3.metric("呪文", int(total_spells))
    col4.metric("平均マナ総量", f"{avg_cmc:.2f}")

    st.subheader("📈 マナカーブ（メインボード / 土地を除く）")
    curve_data = {}
    if not spells_df.empty:
        spells_df["numeric_cmc"] = spells_df["mana value"].astype(int)
        spells_df["マナ総量"] = spells_df["numeric_cmc"].apply(lambda x: min(x, 7))
        curve_data = spells_df.groupby("マナ総量")["count"].sum().to_dict()
        fixed_bins = ["0", "1", "2", "3", "4", "5", "6", "7+"]
        fixed_counts = [curve_data.get(i, 0) for i in range(8)]
        st.bar_chart(pd.DataFrame({"マナ総量": fixed_bins, "count": fixed_counts}).set_index("マナ総量"))

    # --- デッキリストとテキスト確認 ---
    st.subheader("📋 デッキリスト（枚数変更・削除）")

    if st.session_state.not_found_cards:
        st.warning(
            f"DBからテキストを取得できなかったカード: {', '.join(st.session_state.not_found_cards)}"
        )

    deck_payload = build_deck_payload(deck_details)
    st.session_state["deck_payload"] = deck_payload

    with st.expander("📄 取得済みカードテキスト一覧（Gemini連携用データ確認）", expanded=False):
        preview_df = pd.DataFrame(deck_payload)[
            ["board", "count", "name", "mana_cost", "mana_value", "colors", "type", "pt", "format_status", "text"]
        ]
        st.dataframe(
            preview_df,
            use_container_width=True,
            hide_index=True,
            column_config={
                "board": "枠",
                "count": "枚数",
                "name": "カード名",
                "mana_cost": "マナ",
                "mana_value": "総量",
                "colors": "色",
                "type": "タイプ",
                "pt": "P/T",
                "format_status": "ステータス",
                "text": st.column_config.TextColumn("効果テキスト", width="large"),
            },
        )

    deck_card_names = deck_details["name"].unique().tolist()
    if deck_card_names:
        with st.expander("🔍 デッキ内のカード詳細・効果を確認"):
            preview_card = st.selectbox("確認したいカードを選択", deck_card_names, key="preview_deck_card")
            preview_row = deck_details[deck_details["name"] == preview_card].iloc[0]
            render_card_details(preview_row)

    def draw_editor(df_subset):
        if df_subset.empty:
            return pd.DataFrame()
        df_subset = df_subset.copy()
        df_subset["delete"] = False
        cols_to_show = ["delete", "count", "name", "type", "mana cost"]
        return st.data_editor(
            df_subset[cols_to_show],
            column_config={
                "delete": st.column_config.CheckboxColumn("削除", default=False),
                "count": st.column_config.NumberColumn("枚数", min_value=1, max_value=99, step=1),
                "name": st.column_config.TextColumn("カード名", disabled=True),
            },
            disabled=["name", "type", "mana cost"],
            hide_index=True,
            use_container_width=True,
        )

    tab_main, tab_side = st.tabs(["メインボード", "サイドボード"])

    with tab_main:
        if main_df.empty:
            st.info("メインボードにカードがありません。")
            edited_creatures = edited_others = edited_lands = pd.DataFrame()
        else:
            st.write("🌿 **土地**")
            edited_lands = draw_editor(main_df[main_df["category"] == "land"])
            st.write("👹 **クリーチャー**")
            edited_creatures = draw_editor(main_df[main_df["category"] == "creature"])
            st.write("🔥 **その他の呪文**")
            edited_others = draw_editor(main_df[main_df["category"] == "other"])

    with tab_side:
        if side_df.empty:
            st.info("サイドボードにカードがありません。")
            edited_side = pd.DataFrame()
        else:
            edited_side = draw_editor(side_df)

    def collect_edits(df_editor, board_name):
        res = []
        if not df_editor.empty:
            for _, row in df_editor.iterrows():
                if not row.get("delete", False):
                    res.append({"name": row["name"], "count": int(row["count"]), "board": board_name})
        return res

    if st.button("更新（枚数変更・削除を反映）", type="primary"):
        new_deck = []
        new_deck.extend(collect_edits(edited_lands, "main"))
        new_deck.extend(collect_edits(edited_creatures, "main"))
        new_deck.extend(collect_edits(edited_others, "main"))
        new_deck.extend(collect_edits(edited_side, "side"))
        st.session_state.deck = new_deck
        st.rerun()

    # ==========================================
    # ★ AIデッキ診断 ＆ 補強枠の検索連動（API版）
    # ==========================================
    st.divider()
    st.subheader("🤖 AIデッキ診断 ＆ 補強カード検索（API版）")

    col_m, col_u1, col_u2 = st.columns([2, 1, 1])
    with col_m:
        model_choice = st.selectbox(
            "使用モデル",
            options=[
                "gemini-4-hydrogen",
                "gemini-3.8-flash",
                "gemini-3.5-flash-lite",
                "gemini-4-neon",
            ],
            index=0,
            help="混雑時は自動で下位モデルにフォールバックします。Neonは有料API設定時のみ利用可能。",
        )
    with col_u1:
        st.write("")
        exclude_ub = st.checkbox("UB除外", value=True, help="Universes Beyondを検索結果から除外")
    with col_u2:
        st.write("")
        exclude_banned = st.checkbox("禁止除外", value=True, help="Bannedを検索結果から除外")

    user_note = st.text_input(
        "診断時の相談・方針（任意）",
        placeholder="例：対アグロの序盤がキツい / サイドボードを厚くしたい",
    )

    if st.button("✨ このデッキをAI診断する", type="primary", use_container_width=True):
        if "GEMINI_API_KEY" not in st.secrets:
            st.error("Secretsに GEMINI_API_KEY が設定されていません。")
        else:
            diag_stats = {
                "main_count": int(main_count),
                "side_count": int(side_count),
                "land_count": int(total_lands),
                "spell_count": int(total_spells),
                "avg_cmc": round(avg_cmc, 2),
                "mana_curve": {str(k): int(v) for k, v in curve_data.items()},
            }
            with st.spinner(f"{model_choice} でデッキを診断中（混雑時は自動切替）..."):
                try:
                    diag_result, used_model = diagnose_deck_with_gemini(
                        deck_payload=deck_payload,
                        stats=diag_stats,
                        model_name=model_choice,
                        format_name=selected_format,
                        user_note=user_note,
                    )
                    st.session_state["diagnosis"] = diag_result
                    st.session_state["used_model"] = used_model
                    st.session_state.pop("active_spec", None)
                    if used_model != model_choice:
                        st.toast(f"{model_choice} が混雑していたため {used_model} で診断しました", icon="⚡")
                except Exception as e:
                    st.error(f"診断中にエラーが発生しました: {e}")

    if "diagnosis" in st.session_state:
        diag: DeckDiagnosis = st.session_state["diagnosis"]
        used_m = st.session_state.get("used_model", "")
        if used_m:
            st.caption(f"診断モデル: `{used_m}`")
        st.markdown("#### 📋 全体評価")
        st.write(diag.summary)

        c_str, c_weak = st.columns(2)
        with c_str:
            st.markdown("**✅ 強み**")
            for s in diag.strengths:
                st.markdown(f"- {s}")
        with c_weak:
            st.markdown("**⚠️ 弱点・課題**")
            for w in diag.weaknesses:
                st.markdown(f"- {w}")

        if diag.cut_candidates:
            st.markdown("**✂️ 入れ替え候補（抜く・減らす枠）**")
            for cut in diag.cut_candidates:
                st.markdown(f"- **{cut.card_name}**: {cut.reason}")

        st.markdown("#### 🔎 補強枠の提案（最新DBから検索）")
        for idx, spec in enumerate(diag.search_specs):
            with st.expander(f"補強案 {idx + 1}: {spec.reason}", expanded=True):
                st.caption(
                    f"色: `{spec.colors or ['無色']}` / 最大総量: `{spec.max_cmc}` / "
                    f"タイプ: `{spec.card_type or '指定なし'}` / キーワード: `{spec.keywords}`"
                )
                if st.button("この条件でカードプールを検索", key=f"spec_btn_{idx}"):
                    st.session_state["active_spec"] = spec

        if "active_spec" in st.session_state:
            active_spec: SearchSpec = st.session_state["active_spec"]
            st.markdown(f"##### 検索結果：{active_spec.reason}")
            cand_df = filter_card_pool_by_spec(
                df, active_spec, exclude_ub=exclude_ub, exclude_banned=exclude_banned
            )

            if cand_df.empty:
                st.info("条件に完全一致するカードが見つかりませんでした。")
            else:
                st.caption(f"{len(cand_df)} 件ヒット（上位50件を表示）")
                st.dataframe(
                    cand_df[["name", "mana cost", "type", "p/t", "text"]].head(50),
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "name": "カード名",
                        "mana cost": "マナ",
                        "type": "タイプ",
                        "p/t": "P/T",
                        "text": st.column_config.TextColumn("効果テキスト", width="large"),
                    },
                )

                pick_card = st.selectbox("候補カードの詳細確認・追加", cand_df["name"].head(50).tolist(), key="spec_pick")
                pick_row = cand_df[cand_df["name"] == pick_card].iloc[0]
                with st.expander(f"📖 {pick_card} の詳細", expanded=False):
                    render_card_details(pick_row)

                p1, p2, p3 = st.columns([2, 1, 1])
                with p1:
                    pick_qty = st.number_input("追加枚数", min_value=1, max_value=4, value=1, key="spec_qty")
                with p2:
                    st.write("")
                    st.write("")
                    if st.button("メイン追加", key="spec_add_main", use_container_width=True):
                        st.session_state.deck.append({"name": pick_card, "count": pick_qty, "board": "main"})
                        st.toast(f"メインに {pick_card} を追加しました", icon="✅")
                        st.rerun()
                with p3:
                    st.write("")
                    st.write("")
                    if st.button("サイド追加", key="spec_add_side", use_container_width=True):
                        st.session_state.deck.append({"name": pick_card, "count": pick_qty, "board": "side"})
                        st.toast(f"サイドに {pick_card} を追加しました", icon="✅")
                        st.rerun()

    # ==========================================
    # ★ Geminiチャット連携（Proプラン上位モデル用）
    # ==========================================
    st.divider()
    st.subheader("💬 Geminiチャット連携（上位モデル診断 ＆ DB検索）")

    tab_copy, tab_paste = st.tabs(["1. チャットへ渡すデータ＆軽量プール", "2. 返ってきた検索JSONでDB検索"])

    with tab_copy:
        st.markdown("##### 📦 Step 1: チャット添付用の軽量カードプール（CSV）をDL")
        detected_colors = detect_deck_colors(deck_details)
        pool_colors = st.multiselect(
            "プールに含める色（デッキから自動判定・タッチ色の追加も可）",
            options=WUBRG_ORDER,
            default=detected_colors,
            key="light_pool_colors",
        )
        lp1, lp2, lp3, lp4 = st.columns(4)
        with lp1:
            lp_ex_ub = st.checkbox("UB除外", value=True, key="lp_ex_ub")
        with lp2:
            lp_ex_ban = st.checkbox("禁止除外", value=True, key="lp_ex_ban")
        with lp3:
            lp_filter_lands = st.checkbox("他色土地除外", value=True, key="lp_filter_lands")
        with lp4:
            lp_strip_rem = st.checkbox("注釈文を省略", value=True, key="lp_strip_rem", help="括弧内のルール説明を削ってトークンを大幅節約")

        light_csv, light_count = build_lightweight_pool_csv(
            df=df,
            target_colors=pool_colors,
            exclude_ub=lp_ex_ub,
            exclude_banned=lp_ex_ban,
            filter_offcolor_lands=lp_filter_lands,
            strip_reminder=lp_strip_rem,
        )
        size_kb = len(light_csv.encode("utf-8")) / 1024
        char_k = len(light_csv) / 1000
        color_tag = "".join(pool_colors) if pool_colors else "Colorless"
        dl_filename = f"{selected_format}_{color_tag}_Cardpool.csv"

        st.download_button(
            label=f"📥 軽量カードプールをDL（{light_count}枚 / 約{char_k:.0f}k文字・{size_kb:.0f} KB）",
            data=light_csv,
            file_name=dl_filename,
            mime="text/csv",
            type="primary",
            use_container_width=True,
        )

        st.markdown("##### 📋 Step 2: 診断用プロンプトをコピーしてチャットに貼付")
        chat_note = st.text_input(
            "チャットで相談したいこと（任意）",
            placeholder="例：対アグロの序盤がキツい。辛口で改善案を出して。",
            key="chat_export_note",
        )

        chat_stats = {
            "format": selected_format,
            "main_count": int(main_count),
            "side_count": int(side_count),
            "land_count": int(total_lands),
            "spell_count": int(total_spells),
            "avg_cmc": round(avg_cmc, 2),
            "mana_curve": {str(k): int(v) for k, v in curve_data.items()},
        }

        fence = "`" * 3
        chat_prompt = (
            "以下のMTGデッキデータ（正確なオラクルテキスト付き）と、あわせて添付した軽量カードプールファイル（CSV）を元に、熟練ビルダーとして辛口で診断し、具体的な入れ替え案を提案してください。\n\n"
            "【厳守ルール】\n"
            "1. 渡されたデッキデータと添付されたCSVファイルに記載されたカード情報のみを事実として扱うこと。ファイルに存在しないカードは絶対に提案しないこと。\n"
            "2. 添付CSVは該当フォーマットのリーガルカード（UB・禁止除外済み）かつ採用可能な色に絞り込み済みなので、入れ替え候補は必ずこのCSVの中から選ぶこと。\n"
            "3. 抽象論ではなく、デッキ内の具体的なカード名を挙げて「OUT（抜く・減らす候補）」と、添付CSVから選んだ「IN（入れ替え候補）」をセットで提案し、シナジーやマナカーブの観点から理由を明確にすること。\n"
            "4. 最後に、アプリ側のDB検索でも確認できるよう、補強枠の検索条件（search_specs）を以下のJSON形式で出力すること。\n\n"
            f"【相談内容】\n{chat_note if chat_note.strip() else '総合的に診断し、添付CSVから具体的な入れ替え案を出してほしい'}\n\n"
            "【出力してほしい検索用JSONの形式】\n"
            f"{fence}json\n"
            "[\n"
            "  {\n"
            '    "reason": "補強すべき理由（日本語）",\n'
            '    "colors": ["W", "B"],\n'
            '    "max_cmc": 2,\n'
            '    "card_type": "Instant",\n'
            '    "keywords": ["exile", "destroy"]\n'
            "  }\n"
            "]\n"
            f"{fence}\n\n"
            f"【デッキ集計データ】\n{json.dumps(chat_stats, ensure_ascii=False, indent=2)}\n\n"
            f"【採用カード一覧】\n{json.dumps(deck_payload, ensure_ascii=False, indent=2)}\n"
        )
        with st.expander("📋 診断用プロンプトを表示・コピー", expanded=False):
            st.caption("Step 1のCSVファイルをGeminiチャットに添付し、右上のコピーボタンから貼り付けて送信してください。")
            st.code(chat_prompt, language="markdown")

    with tab_paste:
        c_ub, c_ban = st.columns(2)
        with c_ub:
            chat_exclude_ub = st.checkbox("UB除外", value=True, key="chat_ex_ub")
        with c_ban:
            chat_exclude_banned = st.checkbox("禁止除外", value=True, key="chat_ex_ban")

        pasted_json = st.text_area(
            "Geminiチャットが出力した検索用JSONを貼り付け",
            height=180,
            placeholder='[\n  {\n    "reason": "対アグロ用の軽量除去",\n    "colors": ["B"],\n    "max_cmc": 2,\n    "card_type": "Instant",\n    "keywords": ["destroy", "exile"]\n  }\n]',
            key="pasted_spec_json",
        )

        if st.button("🔎 貼り付けた条件を読み込む", type="primary", use_container_width=True):
            if pasted_json.strip():
                try:
                    fence_pat = "`" * 3
                    cleaned = re.sub(
                        rf"^{fence_pat}(?:json)?\s*|\s*{fence_pat}$",
                        "",
                        pasted_json.strip(),
                        flags=re.MULTILINE,
                    )
                    raw_data = json.loads(cleaned)
                    if isinstance(raw_data, dict):
                        raw_data = [raw_data]
                    parsed_specs = [SearchSpec.model_validate(item) for item in raw_data]
                    st.session_state["chat_specs"] = parsed_specs
                    st.session_state.pop("active_chat_spec", None)
                    st.success(f"{len(parsed_specs)} 件の検索条件を読み込みました！")
                except Exception as e:
                    st.error(f"JSONの読み込みに失敗しました: {e}")

        if "chat_specs" in st.session_state:
            for idx, spec in enumerate(st.session_state["chat_specs"]):
                with st.expander(f"補強案 {idx + 1}: {spec.reason}", expanded=True):
                    st.caption(
                        f"色: `{spec.colors or ['無色']}` / 最大総量: `{spec.max_cmc}` / "
                        f"タイプ: `{spec.card_type or '指定なし'}` / キーワード: `{spec.keywords}`"
                    )
                    if st.button("この条件で最新DBを検索", key=f"chat_spec_btn_{idx}"):
                        st.session_state["active_chat_spec"] = spec

        if "active_chat_spec" in st.session_state:
            active_spec: SearchSpec = st.session_state["active_chat_spec"]
            st.markdown(f"##### 検索結果：{active_spec.reason}")
            cand_df = filter_card_pool_by_spec(
                df, active_spec, exclude_ub=chat_exclude_ub, exclude_banned=chat_exclude_banned
            )

            if cand_df.empty:
                st.info("条件に一致するカードが見つかりませんでした。")
            else:
                st.caption(f"{len(cand_df)} 件ヒット（上位50件を表示）")
                st.dataframe(
                    cand_df[["name", "mana cost", "type", "p/t", "text"]].head(50),
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "name": "カード名",
                        "mana cost": "マナ",
                        "type": "タイプ",
                        "p/t": "P/T",
                        "text": st.column_config.TextColumn("効果テキスト", width="large"),
                    },
                )

                pick_card = st.selectbox(
                    "候補カードの詳細確認・追加",
                    cand_df["name"].head(50).tolist(),
                    key="chat_spec_pick",
                )
                pick_row = cand_df[cand_df["name"] == pick_card].iloc[0]
                with st.expander(f"📖 {pick_card} の詳細", expanded=False):
                    render_card_details(pick_row)

                p1, p2, p3 = st.columns([2, 1, 1])
                with p1:
                    pick_qty = st.number_input("追加枚数", min_value=1, max_value=4, value=1, key="chat_spec_qty")
                with p2:
                    st.write("")
                    st.write("")
                    if st.button("メイン追加", key="chat_add_main", use_container_width=True):
                        st.session_state.deck.append({"name": pick_card, "count": pick_qty, "board": "main"})
                        st.toast(f"メインに {pick_card} を追加しました", icon="✅")
                        st.rerun()
                with p3:
                    st.write("")
                    st.write("")
                    if st.button("サイド追加", key="chat_add_side", use_container_width=True):
                        st.session_state.deck.append({"name": pick_card, "count": pick_qty, "board": "side"})
                        st.toast(f"サイドに {pick_card} を追加しました", icon="✅")
                        st.rerun()

    # --- エクスポート（サイドボード対応） ---
    st.divider()
    st.subheader("アリーナ用エクスポート")
    export_lines = [f"Format: {selected_format}", "", "Deck"]
    for _, row in main_df.iterrows():
        export_lines.append(f"{row['count']} {row['name']}")

    if not side_df.empty:
        export_lines.extend(["", "Sideboard"])
        for _, row in side_df.iterrows():
            export_lines.append(f"{row['count']} {row['name']}")

    export_text = "\n".join(export_lines)
    with st.expander("📋 アリーナ用エクスポートを表示・コピー", expanded=False):
        st.code(export_text, language="text")

    if st.button("🗑️ デッキをすべてリセット", use_container_width=True):
        st.session_state.deck = []
        st.session_state.not_found_cards = []
        clear_ai_states()
        st.session_state.pending_clear_search = True
        st.rerun()
else:
    st.info("上の検索バーからカードを追加してください。")

st.divider()

# ==========================================
# 7. デッキの保存・読み込みエリア
# ==========================================
st.header("💾 デッキの保存・読み込み")

col_import, col_export = st.columns(2)

with col_export:
    st.subheader("📤 保存 (ダウンロード)")
    if not deck_df.empty:
        st.download_button(
            label="テキストファイルとして保存",
            data=export_text,
            file_name="my_deck.txt",
            mime="text/plain",
            type="primary",
            use_container_width=True,
        )
        st.info("MTGアリーナ互換の形式で保存されます。")
    else:
        st.info("デッキが空です。")

with col_import:
    st.subheader("📥 読み込み (自動判定)")
    import_text = st.text_area("テキストを貼り付け", height=150)

    if st.button("テキストからデッキを復元", use_container_width=True):
        if import_text.strip():
            new_deck = []
            detected_format = None

            current_board = "main"
            empty_line_count = 0
            has_main_cards = False

            for line in import_text.split("\n"):
                line = line.strip()
                if not line:
                    empty_line_count += 1
                    continue

                line_lower = line.lower()

                if line_lower.startswith("format:"):
                    fmt_str = line_lower.split(":", 1)[1].strip()
                    if "standard" in fmt_str:
                        detected_format = "Standard"
                    elif "pioneer" in fmt_str:
                        detected_format = "Pioneer"
                    elif "modern" in fmt_str:
                        detected_format = "Modern"
                    empty_line_count = 0
                    continue

                clean_line = line_lower.strip("[]【】/:- ")
                if (
                    clean_line in ["deck", "commander", "maindeck", "デッキ", "メインボード", "メイン", "統率者"]
                    or line_lower.startswith("// main")
                ):
                    current_board = "main"
                    empty_line_count = 0
                    continue

                if clean_line in ["sideboard", "side", "サイドボード", "サイド"] or line_lower.startswith("// side"):
                    current_board = "side"
                    empty_line_count = 0
                    continue

                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[0].isdigit():
                    if has_main_cards and current_board == "main" and empty_line_count >= 1:
                        current_board = "side"

                    raw_name = parts[1].strip()
                    card_name = raw_name.split(" (")[0] if " (" in raw_name else raw_name

                    new_deck.append({"name": card_name, "count": int(parts[0]), "board": current_board})

                    if current_board == "main":
                        has_main_cards = True

                empty_line_count = 0

            if new_deck:
                if not detected_format:
                    card_names_lower = [card["name"].lower() for card in new_deck]
                    for check_fmt in ["Standard", "Pioneer", "Modern"]:
                        temp_df = load_data(check_fmt)
                        if not temp_df.empty:
                            valid_names = set(temp_df["name_lower"]).union(set(temp_df["front_name_lower"]))
                            if all(name in valid_names for name in card_names_lower):
                                detected_format = check_fmt
                                break

                target_fmt = detected_format or st.session_state.current_format
                target_df = load_data(target_fmt)

                resolved_deck = []
                not_found_cards = []
                for card in new_deck:
                    resolved_name = resolve_card_name(card["name"], target_df)
                    if resolved_name:
                        resolved_deck.append({
                            "name": resolved_name,
                            "count": card["count"],
                            "board": card["board"],
                        })
                    else:
                        resolved_deck.append(card)
                        not_found_cards.append(card["name"])

                if detected_format and detected_format != st.session_state.current_format:
                    st.session_state.pending_format = detected_format

                st.session_state.deck = resolved_deck
                st.session_state.not_found_cards = not_found_cards
                clear_ai_states()
                st.success(f"デッキを読み込みました！ (自動判定: {detected_format or '不明'})")
                st.session_state.pending_clear_search = True
                st.rerun()
            else:
                st.error("読み込めるカードが見つかりませんでした。")
