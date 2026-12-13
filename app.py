"""Streamlit 진입점.

사용자는 IT에 익숙하지 않은 회계사이므로, 사이드바에는 업무 순서대로 번호를 붙인
메뉴(PAGES_MAIN)만 보여준다. DB 관리/성능 측정 같은 화면(PAGES_ADMIN)은
'관리자 메뉴 보기'를 체크해야 나타난다. 기술 용어로 된 설명은 각 화면에서
'자세히 보기'(접힌 영역) 안에 넣어 둔다.
threshold/embedding_floor 같은 값은 config/model_config.yaml을 직접 편집해서 바꾼다.
"""

import time
from pathlib import Path

import polars as pl
import streamlit as st

from src.column_mapper import (
    CONTEXT_FIELDS,
    FIELD_LABELS,
    REQUIRED_FIELDS,
    build_context_text,
    validate_mapping,
)
from src.config_loader import get_context_rerank_embedding_floor, get_fuzzy_auto_threshold, load_settings
from src.data_loader import load_journal_file
from src.database.connection import check_connection, get_engine, get_session
from src.database.repository import (
    add_alias,
    add_institution,
    get_db_counts,
    init_db,
    list_aliases,
    list_institutions,
    list_institutions_with_aliases,
    seed_sample_master_data,
    set_alias_active,
    set_institution_active,
)
from src.database.results_repository import (
    add_feedback_label,
    add_human_reviews_bulk,
    add_performance_log,
    apply_review_to_results,
    complete_processing_run,
    count_feedback_labels,
    count_human_reviews,
    delete_processing_run,
    find_result_ids,
    list_processing_runs,
    load_run_as_dataframe,
    save_completeness_results,
    save_normalization_results,
    start_processing_run,
)
from src.auth import require_password
from src.completeness_checker import (
    compare_completeness,
    get_institution_detail_rows,
    normalize_company_list,
    summarize_journal_by_institution,
)
from src.evaluation import compute_metrics, run_all_variants
from src.export_service import build_excel_report
from src.human_review import REVIEW_ACTIONS, apply_human_decision
from src.normalization_pipeline import RESULT_FIELDS, apply_normalization, build_persistable_rows
from src.description_scanner import MENTION_COLUMN, MENTION_SEPARATOR
from src.review_explainer import explain_review_item
from src.synthetic_data_generator import generate_synthetic_journal

INSTITUTION_TYPES = ["BANK", "SECURITIES", "INSURANCE", "SAVINGS_BANK", "CARD", "CAPITAL", "MUTUAL", "GUARANTEE", "OTHER"]

settings = load_settings()

st.set_page_config(page_title=settings["app"]["title"], layout="wide")

# Streamlit 기본 모양(큰 제목, 장식 띠, 둥근 버튼)을 업무용 프로그램처럼 차분하게 바꾼다.
# 폰트를 못 받아오면(오프라인) 맑은 고딕으로 대체된다.
st.markdown(
    """
    <style>
    @import url("https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/static/pretendard.min.css");
    html, body, [class*="css"], .stMarkdown, .stText, button, input, textarea, select {
        font-family: "Pretendard", "Malgun Gothic", "맑은 고딕", sans-serif !important;
    }
    [data-testid="stDecoration"] { display: none; }
    header[data-testid="stHeader"] { background: transparent; }
    .block-container { padding-top: 2rem; max-width: 1200px; }
    h1 { font-size: 1.5rem !important; font-weight: 700 !important; letter-spacing: -0.01em;
         padding-bottom: 0.6rem !important; border-bottom: 1px solid #D0D5DD; margin-bottom: 0.8rem !important; }
    h2, h3 { font-size: 1.1rem !important; font-weight: 600 !important; margin-top: 1.2rem !important; }
    p, li, label { font-size: 0.95rem; }
    .stButton > button, .stDownloadButton > button, .stFormSubmitButton > button {
        border-radius: 4px; border: 1px solid #1F3A5F; color: #1F3A5F; background: #FFFFFF;
        font-weight: 500; padding: 0.35rem 1rem;
    }
    .stButton > button:hover, .stDownloadButton > button:hover, .stFormSubmitButton > button:hover {
        background: #1F3A5F; color: #FFFFFF; border-color: #1F3A5F;
    }
    [data-testid="stSidebar"] { border-right: 1px solid #E4E7EC; }
    [data-testid="stSidebar"] h1 { font-size: 1rem !important; border-bottom: none; }
    [data-testid="stExpander"] details { border-radius: 4px; border-color: #E4E7EC; }
    [data-testid="stMetric"] { border: 1px solid #E4E7EC; border-radius: 4px; padding: 0.6rem 0.9rem; }
    [data-testid="stMetricValue"] { font-size: 1.5rem; }
    [data-testid="stAlert"] { border-radius: 4px; }
    </style>
    """,
    unsafe_allow_html=True,
)

if not require_password(settings["app"]["title"]):
    st.stop()

if "journal_df" not in st.session_state:
    st.session_state.journal_df = None
if "column_mapping" not in st.session_state:
    st.session_state.column_mapping = {}
if "normalized_df" not in st.session_state:
    st.session_state.normalized_df = None
if "source_file_name" not in st.session_state:
    st.session_state.source_file_name = None
if "source_file_type" not in st.session_state:
    st.session_state.source_file_type = None
if "current_run_id" not in st.session_state:
    st.session_state.current_run_id = None
if "company_df" not in st.session_state:
    st.session_state.company_df = None
if "company_column" not in st.session_state:
    st.session_state.company_column = None
if "company_result_df" not in st.session_state:
    st.session_state.company_result_df = None
if "completeness_result" not in st.session_state:
    st.session_state.completeness_result = None
if "model_performance_results" not in st.session_state:
    st.session_state.model_performance_results = None
if "processing_performance_result" not in st.session_state:
    st.session_state.processing_performance_result = None
if "excel_bytes" not in st.session_state:
    st.session_state.excel_bytes = None

PAGE_UPLOAD = "1. 분개장 올리기"
PAGE_MAPPING = "2. 항목 지정"
PAGE_NORMALIZE = "3. 금융기관 찾기"
PAGE_REVIEW = "4. 직접 확인"
PAGE_COMPANY = "5. 회사 제출 목록"
PAGE_COMPLETENESS = "6. 누락 후보 확인"
PAGES_MAIN = [PAGE_UPLOAD, PAGE_MAPPING, PAGE_NORMALIZE, PAGE_REVIEW, PAGE_COMPANY, PAGE_COMPLETENESS]

PAGE_DASHBOARD = "처리 현황"
PAGE_SAVED_RUNS = "저장된 작업"
PAGE_INSTITUTIONS = "금융기관 목록 관리"
PAGE_ALIASES = "별칭 관리"
PAGE_FEEDBACK = "확인 기록"
PAGE_MODEL_PERF = "정확도 평가"
PAGE_PROC_PERF = "속도 측정"
PAGES_ADMIN = [
    PAGE_DASHBOARD,
    PAGE_SAVED_RUNS,
    PAGE_INSTITUTIONS,
    PAGE_ALIASES,
    PAGE_FEEDBACK,
    PAGE_MODEL_PERF,
    PAGE_PROC_PERF,
]

# 화면에 보여줄 때 쓰는 쉬운 이름. 내부 데이터 값은 그대로 둔다.
STATUS_LABELS = {
    "AUTO": "자동 확정",
    "NEEDS_REVIEW": "확인 필요",
    "HUMAN": "직접 확정",
    "NOT_FINANCIAL_INSTITUTION": "금융기관 아님",
    "HOLD": "보류",
    "EXCLUDED": "일반 거래처(제외)",
}
# 분개장 원본 표를 보여줄 때 프로그램이 붙인 열의 쉬운 이름
JOURNAL_DISPLAY_LABELS = {MENTION_COLUMN: "적요 속 금융기관"}
PREVIEW_COLUMN_LABELS = {
    "detected_expression": "거래처(원문)",
    "canonical_institution": "판단한 금융기관",
    "review_status": "상태",
}

st.sidebar.title(settings["app"]["title"])
show_admin = st.sidebar.checkbox("관리자 메뉴 보기", value=False)
page = st.sidebar.radio("순서대로 진행하세요", PAGES_MAIN + (PAGES_ADMIN if show_admin else []))
st.sidebar.caption("최종 판단은 항상 감사인이 합니다. 이 프로그램은 빠뜨리기 쉬운 후보를 찾아 보여주는 보조 도구입니다.")


def _technical_note(text: str):
    """기술적인 설명은 접어 두고, 궁금한 사람만 펼쳐 보게 한다."""
    with st.expander("자세히 보기"):
        st.caption(text)


def _friendly_preview(df: pl.DataFrame) -> pl.DataFrame:
    """결과 표를 쉬운 열 이름/상태 이름으로 바꿔서 보여준다."""
    cols = [c for c in PREVIEW_COLUMN_LABELS if c in df.columns]
    return (
        df.select(cols)
        .unique()
        .with_columns(pl.col("review_status").replace(STATUS_LABELS))
        .rename(PREVIEW_COLUMN_LABELS)
    )


def page_dashboard():
    st.title(PAGE_DASHBOARD)
    df = st.session_state.journal_df
    if df is None:
        st.info(f"아직 불러온 분개장이 없습니다. '{PAGE_UPLOAD}'에서 파일을 올리세요.")
        return

    col1, col2 = st.columns(2)
    col1.metric("총 분개 수", f"{df.height:,}")
    col2.metric("열 수", df.width)

    result_df = st.session_state.normalized_df
    if result_df is None:
        st.caption(f"'{PAGE_NORMALIZE}'을 실행하면 처리 결과가 여기에 표시됩니다.")
        return

    auto_count = result_df.filter(pl.col("review_status") == "AUTO").height
    needs_review_count = result_df.filter(pl.col("review_status") == "NEEDS_REVIEW").height
    col3, col4 = st.columns(2)
    col3.metric("자동 확정", f"{auto_count:,}")
    col4.metric("확인 필요", f"{needs_review_count:,}")

    with st.expander("자세히 보기 (판단 방법별 건수)"):
        method_counts = result_df.group_by("normalization_method").len().sort("normalization_method")
        st.dataframe(method_counts, use_container_width=True)
        st.caption(
            "CONTEXT_RERANK 방법으로 자동 확정(AUTO)된 건은 문맥의 금융 키워드까지 확인된 경우입니다. "
            "EMBEDDING 방법(context_text 없이 처리된 건)은 문맥 근거가 없어 항상 검토 필요로 남습니다."
        )


def page_upload():
    st.title(PAGE_UPLOAD)
    st.write("검토할 회사의 분개장(총계정원장) 파일을 올리세요. CSV 또는 Excel 파일을 사용할 수 있습니다.")
    tab_upload, tab_sample = st.tabs(["파일 올리기", "연습용 샘플 만들기"])

    with tab_upload:
        uploaded = st.file_uploader("분개장 파일", type=settings["file_upload"]["allowed_extensions"])
        if uploaded is not None:
            try:
                df = load_journal_file(uploaded)
            except Exception as e:
                st.error(f"파일을 읽는 중 오류가 발생했습니다: {e}")
            else:
                st.session_state.journal_df = df
                st.session_state.column_mapping = {}
                st.session_state.normalized_df = None
                st.session_state.current_run_id = None
                st.session_state.source_file_name = uploaded.name
                st.session_state.source_file_type = uploaded.name.rsplit(".", 1)[-1].lower()
                st.success(f"{uploaded.name} 을(를) 불러왔습니다 ({df.height:,}줄). 다음 단계 '{PAGE_MAPPING}'으로 가세요.")

    with tab_sample:
        st.caption("실제 데이터 없이 사용법을 익혀볼 수 있는 가상의 분개장입니다 (실제 고객 데이터 아님).")
        n_rows = st.number_input(
            "만들 줄 수",
            min_value=10,
            max_value=1_000_000,
            value=settings["synthetic_data"]["default_rows"],
            step=10,
        )
        if n_rows > 50_000:
            st.caption("줄 수가 많으면 다음 단계에서 저장하는 데 수십 초가 걸릴 수 있습니다.")
        if st.button("샘플 분개장 만들기"):
            df = generate_synthetic_journal(n_rows=int(n_rows))
            st.session_state.journal_df = df
            st.session_state.column_mapping = {}
            st.session_state.normalized_df = None
            st.session_state.current_run_id = None
            st.session_state.source_file_name = "synthetic_sample.csv"
            st.session_state.source_file_type = "synthetic"
            out_dir = Path("data/synthetic")
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = out_dir / "sample_journal.csv"
            df.write_csv(out_path)
            st.success(f"샘플 {df.height:,}줄을 만들었습니다. 다음 단계 '{PAGE_MAPPING}'으로 가세요.")

    df = st.session_state.journal_df
    if df is not None:
        st.subheader("불러온 내용 (앞부분)")
        st.dataframe(df.head(settings["app"]["max_preview_rows"]), use_container_width=True)


def page_column_mapping():
    st.title(PAGE_MAPPING)
    df = st.session_state.journal_df
    if df is None:
        st.info(f"먼저 '{PAGE_UPLOAD}'에서 분개장을 올리세요.")
        return

    st.write(
        "회사마다 분개장의 열 이름이 다르기 때문에, 각 항목이 파일의 어느 열인지 골라주세요. "
        "'*'는 꼭 골라야 하는 항목입니다. 적요·계정과목·상대계정까지 고르면 판단이 더 정확해집니다."
    )

    columns = df.columns
    options = ["(선택 안 함)"] + columns
    mapping = {}
    for field, label in FIELD_LABELS.items():
        required = field in REQUIRED_FIELDS
        # 파일에 항목 이름과 똑같은 열이 있으면 미리 골라 둔다.
        default_index = options.index(label) if label in options else 0
        selected = st.selectbox(f"{label}{' *' if required else ''}", options, index=default_index, key=f"map_{field}")
        mapping[field] = None if selected == "(선택 안 함)" else selected

    st.session_state.column_mapping = mapping

    errors = validate_mapping(mapping)
    if errors:
        st.warning(" / ".join(errors))
        return

    if st.button("저장"):
        try:
            result_df = build_context_text(df, mapping)
        except Exception as e:
            st.error(str(e))
        else:
            st.session_state.journal_df = result_df
            st.success(f"저장했습니다. 다음 단계 '{PAGE_NORMALIZE}'으로 가세요.")
            with st.expander("자세히 보기 (프로그램이 함께 참고할 문맥)"):
                st.caption("거래처 | 적요 | 계정과목 | 상대계정을 이어 붙인 문맥(context_text)으로 금융기관인지 판단합니다.")
                preview_cols = [mapping[f] for f in CONTEXT_FIELDS if mapping.get(f)] + ["context_text"]
                st.dataframe(
                    result_df.select(preview_cols).head(settings["app"]["max_preview_rows"]),
                    use_container_width=True,
                )


def page_normalization():
    st.title(PAGE_NORMALIZE)
    st.write(
        "분개장의 거래처 이름을 보고 어느 금융기관인지 찾아냅니다. 예를 들어 '농협', 'NH농협', "
        "'농협(대출)'을 모두 'NH농협은행'으로 정리합니다. 확실하지 않은 건은 자동으로 확정하지 않고 "
        f"'{PAGE_REVIEW}'으로 넘깁니다."
    )
    _technical_note(
        "1) Exact Match → Alias Match → Fuzzy Match (FAST PATH) 순서로 시도합니다. "
        "2) 확정하지 못한 표현은 Embedding(AI PATH)으로 후보를 찾습니다. "
        "3) context_text가 있으면, 문맥의 금융 키워드/혼동 방지 키워드로 후보를 재평가합니다 "
        "(Context Reranking). 혼동 방지 키워드가 하나라도 있으면 — Fuzzy로 이미 자동 확정된 "
        "경우까지 포함해서 — 절대 자동 확정하지 않고 검토 필요로 되돌립니다. "
        f"Fuzzy 자동 정규화 threshold: {get_fuzzy_auto_threshold():.1f}점, Context Rerank "
        f"embedding_floor: {get_context_rerank_embedding_floor():.2f} (config/model_config.yaml). "
        "최초 실행 시 임베딩 모델(약 470MB)을 다운로드합니다. 인터넷이 필요하며, "
        "이후에는 로컬에 캐시되어 오프라인으로 동작합니다."
    )

    df = st.session_state.journal_df
    mapping = st.session_state.column_mapping
    if df is None or not mapping.get("vendor"):
        st.info(f"먼저 '{PAGE_UPLOAD}'에서 분개장을 올리고, '{PAGE_MAPPING}'에서 거래처 열을 고른 뒤 저장하세요.")
        return

    if not _show_db_connection_banner():
        return

    vendor_column = mapping["vendor"]
    has_context = "context_text" in df.columns
    if not has_context:
        st.info(f"'{PAGE_MAPPING}'에서 '저장'을 누르지 않아 거래처 이름만으로 판단합니다. 저장하면 더 정확해집니다.")

    threshold = get_fuzzy_auto_threshold()
    embedding_floor = get_context_rerank_embedding_floor()
    use_embedding = True

    if st.button("금융기관 찾기 시작"):
        session = get_session()
        try:
            init_db(get_engine())
            # 기본 금융기관 목록(data/master/financial_institutions.yaml)에서 빠진 기관·별칭을 채운다.
            # 회계사가 관리 화면을 몰라도 항상 최신 목록으로 찾게 하기 위함이다.
            added = seed_sample_master_data(session)
            if added:
                st.caption(f"기본 금융기관 목록에서 {added}개 기관을 새로 등록했습니다.")
            institutions = list_institutions_with_aliases(session, active_only=True)
        finally:
            session.close()

        if not institutions:
            st.warning(f"등록된 금융기관이 없습니다. 관리자 메뉴의 '{PAGE_INSTITUTIONS}'에서 먼저 등록하세요.")
            return

        started = time.perf_counter()
        with st.spinner("찾는 중입니다... (처음 한 번은 몇 분 걸릴 수 있습니다)"):
            result_df, embedding_error = apply_normalization(
                df,
                vendor_column,
                institutions,
                threshold,
                use_embedding=use_embedding,
                context_column="context_text" if has_context else None,
                embedding_floor=embedding_floor,
                description_column=mapping.get("description"),
            )
        elapsed_seconds = time.perf_counter() - started
        st.session_state.normalized_df = result_df
        st.session_state.excel_bytes = None
        if embedding_error:
            st.warning(embedding_error)
        st.success(f"{result_df.height:,}줄을 확인했습니다. ({elapsed_seconds:.1f}초)")

        session = None
        try:
            with st.spinner("결과를 저장하는 중입니다. 끝날 때까지 다른 메뉴로 이동하지 마세요..."):
                institutions_by_id = {i.institution_id: i for i in institutions}
                persistable_rows = build_persistable_rows(
                    result_df,
                    institutions_by_id,
                    voucher_column=mapping.get("voucher_no"),
                    context_column="context_text" if has_context else None,
                )
                session = get_session()
                run = start_processing_run(
                    session,
                    file_name=st.session_state.source_file_name or "unknown",
                    file_type=st.session_state.source_file_type or "unknown",
                    total_rows=result_df.height,
                )
                save_normalization_results(session, run.run_id, persistable_rows)
                complete_processing_run(session, run.run_id, processing_seconds=elapsed_seconds)
                st.session_state.current_run_id = run.run_id
            st.caption("결과를 저장했습니다. 나중에 관리자 메뉴의 '저장된 작업'에서 다시 불러올 수 있습니다.")
        except Exception as e:
            st.warning(f"결과를 저장하지 못했습니다 (이 화면에서는 계속 작업할 수 있습니다): {e}")
        finally:
            if session is not None:
                session.close()

    result_df = st.session_state.normalized_df
    if result_df is not None:
        is_excluded = pl.col("review_status") == "EXCLUDED"
        auto_count = result_df.filter(pl.col("review_status") == "AUTO").height
        review_count = result_df.filter(pl.col("review_status") == "NEEDS_REVIEW").height
        excluded_df = result_df.filter(is_excluded)
        col1, col2, col3 = st.columns(3)
        col1.metric("금융기관으로 자동 확정된 줄", f"{auto_count:,}")
        col2.metric("직접 확인이 필요한 줄", f"{review_count:,}")
        col3.metric("일반 거래처로 제외된 줄", f"{excluded_df.height:,}")
        if review_count:
            st.info(f"확인이 필요한 건이 있습니다. 다음 단계 '{PAGE_REVIEW}'으로 가세요.")

        st.subheader("찾은 금융기관 (거래처별)")
        st.dataframe(
            _friendly_preview(result_df.filter(~is_excluded)).head(settings["app"]["max_preview_rows"]),
            use_container_width=True,
            hide_index=True,
        )
        if excluded_df.height:
            excluded_names = excluded_df.select(pl.col("detected_expression").unique().sort()).to_series().to_list()
            with st.expander(f"제외된 일반 거래처 보기 ({len(excluded_names):,}곳)"):
                st.caption(
                    "이름·적요·계정 어디에도 금융기관이라는 근거(은행·증권·보험 같은 말, 등록된 기관과 "
                    "비슷한 이름, 대출·이자 같은 거래)가 없어 제외한 거래처입니다."
                )
                st.write(", ".join(excluded_names))

        if MENTION_COLUMN in result_df.columns:
            _show_description_mentions(result_df)

        with st.expander("자세히 보기 (판단 점수와 근거)"):
            detail_cols = [
                "detected_expression",
                "canonical_institution",
                "normalization_method",
                "top1_score",
                "top2_candidate",
                "top2_score",
                "review_status",
                "reason",
            ]
            st.dataframe(
                result_df.select(detail_cols).unique().head(settings["app"]["max_preview_rows"]),
                use_container_width=True,
            )

        st.subheader("Excel로 내려받기")
        st.caption("줄이 많으면 만드는 데 시간이 걸려서, 버튼을 누를 때만 만듭니다.")
        if st.button("Excel 만들기"):
            with st.spinner("Excel 생성 중..."):
                institution_summary = (
                    result_df.group_by("canonical_institution")
                    .agg(pl.len().alias("건수"))
                    .filter(pl.col("canonical_institution").is_not_null())
                    .sort("건수", descending=True)
                )
                manual_review = result_df.filter(pl.col("review_status") == "NEEDS_REVIEW")
                st.session_state.excel_bytes = build_excel_report(
                    {
                        "Normalized_Journal": result_df,
                        "Institution_Summary": institution_summary,
                        "Manual_Review": manual_review,
                    }
                )

        if st.session_state.excel_bytes is not None:
            st.download_button(
                "Excel 내려받기",
                data=st.session_state.excel_bytes,
                file_name="normalization_result.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )


TYPE_IN_OPTION = "(직접 입력)"
INSTITUTION_TYPE_LABELS = {
    "은행": "BANK",
    "증권": "SECURITIES",
    "보험": "INSURANCE",
    "저축은행": "SAVINGS_BANK",
    "카드": "CARD",
    "캐피탈·리스": "CAPITAL",
    "농협·신협·새마을금고 등 조합": "MUTUAL",
    "보증기관·공제조합": "GUARANTEE",
    "기타": "OTHER",
}


def _get_or_create_institution(name: str, institution_type: str) -> tuple[int, str]:
    """직접 입력한 기관명이 이미 등록돼 있으면 그 기관을, 없으면 새로 등록해서 (id, 이름)을 돌려준다."""
    session = get_session()
    try:
        existing = {i.canonical_name.casefold(): i for i in list_institutions(session)}
        institution = existing.get(name.casefold())
        if institution is None:
            institution = add_institution(session, canonical_name=name, institution_type=institution_type)
        elif not institution.active:
            set_institution_active(session, institution.institution_id, True)
        return institution.institution_id, institution.canonical_name
    finally:
        session.close()


def _show_description_mentions(result_df: pl.DataFrame):
    """적요에 이름이 적힌 금융기관을 기관별로 보여준다 (거래처가 일반 회사여도 단서가 됨)."""
    st.subheader("적요에서 발견한 금융기관")
    mentioned = result_df.filter(pl.col(MENTION_COLUMN).is_not_null())
    if mentioned.height == 0:
        st.caption("적요에 금융기관 이름이 적힌 분개가 없습니다.")
        return

    vendor_names = set(
        result_df.filter(pl.col("review_status").is_in(["AUTO", "HUMAN"]))["canonical_institution"].drop_nulls().to_list()
    )
    exploded = (
        mentioned.with_columns(pl.col(MENTION_COLUMN).str.split(MENTION_SEPARATOR).alias("__name"))
        .explode("__name")
    )
    summary = (
        exploded.group_by("__name")
        .agg(pl.len().alias("적요에 나온 줄 수"), pl.col("detected_expression").unique().sort().alias("__vendors"))
        .sort("__name")
        .with_columns(
            pl.col("__vendors").list.head(3).list.join(", ").alias("그때 거래처 (예시)"),
            pl.when(pl.col("__name").is_in(list(vendor_names)))
            .then(pl.lit("예"))
            .otherwise(pl.lit("아니오 — 적요에서만 발견"))
            .alias("거래처로도 나옴"),
        )
        .rename({"__name": "금융기관"})
        .select(["금융기관", "적요에 나온 줄 수", "그때 거래처 (예시)", "거래처로도 나옴"])
    )
    st.caption(
        "거래처가 일반 회사여도 적요에 '하나은행 송금'처럼 금융기관이 적혀 있으면, 회사가 그 금융기관과 "
        "거래한다는 단서입니다. 이 금융기관들도 '누락 후보 확인' 비교에 포함됩니다."
    )
    st.dataframe(summary, use_container_width=True, hide_index=True)


def page_human_review():
    st.title(PAGE_REVIEW)
    st.write(
        "프로그램이 확신하지 못한 거래처입니다. 각 항목을 열어 실제 분개 내용을 보고, "
        "금융기관이 맞는지 직접 판단해 주세요."
    )
    _technical_note(
        "'금융기관 찾기'를 거친 결과라면 여기서 내린 판단이 PostgreSQL의 "
        "normalization_results/human_reviews/feedback_labels에 저장됩니다. (저장된 run_id가 "
        "없으면 화면에만 반영됩니다.)"
    )

    result_df = st.session_state.normalized_df
    if result_df is None:
        st.info(f"먼저 '{PAGE_NORMALIZE}'을 실행하세요.")
        return

    has_context = "context_text" in result_df.columns
    key_cols = ["detected_expression"] + (["context_text"] if has_context else [])
    display_cols = key_cols + [
        "canonical_institution",
        "institution_id",
        "normalization_method",
        "top1_score",
        "top2_candidate",
        "top2_score",
        "reason",
    ]

    needs_review = result_df.filter(pl.col("review_status") == "NEEDS_REVIEW").select(display_cols).unique(subset=key_cols)
    st.write(f"확인할 거래처: **{needs_review.height}건**")

    if needs_review.height == 0:
        st.success(f"확인할 항목이 없습니다. 다음 단계 '{PAGE_COMPANY}'로 가세요.")
        return

    session = get_session()
    try:
        institutions = list_institutions(session, active_only=True)
    finally:
        session.close()
    institution_options = {i.canonical_name: (i.institution_id, i.canonical_name) for i in institutions}
    institutions_by_name = {i.canonical_name: i for i in institutions}
    embedding_floor = get_context_rerank_embedding_floor()
    mapping = st.session_state.column_mapping
    field_labels = [FIELD_LABELS[f] for f in CONTEXT_FIELDS if mapping.get(f)] or None

    max_rows_to_show = 30
    rows = needs_review.head(max_rows_to_show).to_dicts()
    if needs_review.height > max_rows_to_show:
        st.caption(f"앞의 {max_rows_to_show}건만 표시합니다 (전체 {needs_review.height}건). 처리하면 다음 건이 나타납니다.")

    # 분개장 원본 컬럼만 남기기 위해 정규화 과정에서 덧붙인 컬럼은 숨긴다.
    added_cols = set(RESULT_FIELDS) | {"detected_expression", "context_text", "institution_type"}
    journal_cols = [c for c in result_df.columns if c not in added_cols]
    max_journal_rows = 50

    for i, row in enumerate(rows):
        label = f"{row['detected_expression']} → {row.get('canonical_institution') or '후보 없음'}"
        with st.expander(label):
            # 사람이 직접 판단할 수 있도록 이 표현이 나온 분개장 원본 줄을 먼저 보여준다.
            match_filter = pl.all_horizontal([pl.col(col).eq_missing(row[col]) for col in key_cols])
            journal_rows = result_df.filter(match_filter).select(journal_cols).rename(JOURNAL_DISPLAY_LABELS, strict=False)
            st.markdown(f"**해당 분개장 ({journal_rows.height:,}줄)**")
            if journal_rows.height > max_journal_rows:
                st.caption(f"앞의 {max_journal_rows}줄만 표시합니다.")
            st.dataframe(journal_rows.head(max_journal_rows), hide_index=True, use_container_width=True)
            if journal_cols == ["original_row_id"]:
                st.caption(
                    "저장된 실행을 불러온 경우라 금액/날짜 같은 원본 컬럼은 없습니다 "
                    "(전표번호만 표시). 원본을 보려면 분개장을 다시 올려 정규화를 실행하세요."
                )

            explanation = explain_review_item(
                row,
                institutions_by_name.get(row.get("canonical_institution")),
                embedding_floor=embedding_floor,
                institution_count=len(institutions),
                field_labels=field_labels,
                institution_names=list(institutions_by_name) if len(institutions) <= 5 else None,
            )
            lines = [f"**프로그램 추천: {row.get('canonical_institution') or '후보 없음'}**"]
            if explanation.why_candidate:
                lines.append("\n**왜 이 기관이 나왔나**")
                lines += [f"- {t}" for t in explanation.why_candidate]
            if explanation.why_not_auto:
                lines.append("\n**왜 자동으로 확정하지 않았나**")
                lines += [f"- {t}" for t in explanation.why_not_auto]
            if explanation.hint:
                lines.append(f"\n참고: {explanation.hint}")
            st.info("\n".join(lines))
            # expander 안에는 expander를 또 넣을 수 없어서 토글로 접어 둔다.
            if st.toggle("자세히 보기 (판단 점수와 근거)", key=f"review_detail_{i}"):
                st.caption(
                    f"방법: {row.get('normalization_method')} · Top1 점수: {row.get('top1_score')} · "
                    f"Top2: {row.get('top2_candidate') or '-'} ({row.get('top2_score')}) · 근거: {row.get('reason') or '-'}"
                )

            action_label = st.radio("판단", list(REVIEW_ACTIONS.keys()), key=f"review_action_{i}", horizontal=True)
            override_institution = None
            typed_name, typed_type = "", None
            if action_label == "다른 금융기관으로 변경":
                selected_name = st.selectbox(
                    "변경할 기관", list(institution_options.keys()) + [TYPE_IN_OPTION], key=f"review_override_{i}"
                )
                if selected_name == TYPE_IN_OPTION:
                    typed_name = st.text_input(
                        "금융기관 이름", key=f"review_typed_name_{i}", placeholder="예: NH투자증권"
                    ).strip()
                    typed_type = st.selectbox(
                        "종류", list(INSTITUTION_TYPE_LABELS.keys()), key=f"review_typed_type_{i}"
                    )
                    st.caption("목록에 없는 이름이면 금융기관 목록에 새로 등록됩니다.")
                else:
                    override_institution = institution_options[selected_name]

            if st.button("적용", key=f"review_apply_{i}"):
                match_columns = {col: row[col] for col in key_cols}
                action = REVIEW_ACTIONS[action_label]

                if action == "CHANGE_INSTITUTION" and override_institution is None:
                    if not typed_name:
                        st.warning("금융기관 이름을 입력하세요.")
                        continue
                    try:
                        override_institution = _get_or_create_institution(
                            typed_name, INSTITUTION_TYPE_LABELS[typed_type]
                        )
                    except Exception as e:
                        st.warning(f"금융기관을 등록하지 못했습니다: {e}")
                        continue

                model_prediction = row.get("canonical_institution")
                if action == "APPROVE":
                    new_canonical, new_institution_id = model_prediction, row.get("institution_id")
                    user_decision = model_prediction
                elif action == "CHANGE_INSTITUTION":
                    new_institution_id, new_canonical = override_institution
                    user_decision = new_canonical
                elif action == "NOT_FINANCIAL_INSTITUTION":
                    new_canonical, new_institution_id = None, None
                    user_decision = "NOT_FINANCIAL_INSTITUTION"
                else:  # HOLD
                    new_canonical, new_institution_id = model_prediction, row.get("institution_id")
                    user_decision = "HOLD"

                st.session_state.normalized_df = apply_human_decision(
                    st.session_state.normalized_df, match_columns, action, override_institution
                )

                run_id = st.session_state.current_run_id
                if run_id is None:
                    st.success("반영했습니다. (이 화면에서만 반영되고 저장되지는 않았습니다)")
                else:
                    session = None
                    try:
                        with st.spinner("저장하는 중입니다. 끝날 때까지 다른 항목을 누르지 마세요..."):
                            session = get_session()
                            result_ids = find_result_ids(
                                session, run_id, row["detected_expression"], row.get("context_text") if has_context else None
                            )
                            new_review_status = "AUTO" if action in ("APPROVE", "CHANGE_INSTITUTION") else action
                            apply_review_to_results(
                                session, result_ids, new_review_status, new_canonical, new_institution_id,
                                normalization_method="HUMAN",
                            )
                            reviews = add_human_reviews_bulk(session, result_ids, model_prediction, user_decision, action)
                            review_id = reviews[-1].review_id if reviews else None
                            if review_id is not None:
                                add_feedback_label(
                                    session,
                                    original_expression=row["detected_expression"],
                                    context_text=row.get("context_text") if has_context else None,
                                    model_prediction=model_prediction,
                                    confirmed_label=user_decision,
                                    source_review_id=review_id,
                                )
                        st.success(f"반영했습니다. 저장도 완료했습니다 ({len(result_ids):,}줄).")
                    except Exception as e:
                        st.warning(f"화면에는 반영했지만 저장에는 실패했습니다: {e}")
                    finally:
                        if session is not None:
                            session.close()


def _show_db_connection_banner() -> bool:
    """연결 상태를 화면에 보여준다. 연결돼 있으면 True를 반환한다."""
    connected, message = check_connection()
    if not connected:
        st.warning("저장소(데이터베이스)에 연결되지 않았습니다. 담당자에게 문의하세요.")
        with st.expander("자세히 보기"):
            st.caption(f"PostgreSQL 연결 실패: {message} — README.md의 'PostgreSQL 연결 방법'을 참고하세요.")
        return False
    return True


def page_institution_master():
    st.title(PAGE_INSTITUTIONS)
    if not _show_db_connection_banner():
        return

    session = get_session()
    try:
        init_db(get_engine())

        if st.button("기본 금융기관 목록 넣기/업데이트"):
            added = seed_sample_master_data(session)
            st.success(f"{added}개 기관을 추가했습니다. (이미 있는 기관은 건너뛰고, 빠진 별칭만 채움)")
        st.caption(
            "기본 목록은 data/master/financial_institutions.yaml 파일입니다. 지역농협·신협·새마을금고 등 "
            "조합은 목록에 넣지 않고 이름 끝말로 찾습니다."
        )

        institutions = list_institutions(session)
        st.subheader(f"등록된 금융기관 ({len(institutions)}개)")
        if institutions:
            st.dataframe(
                [
                    {
                        "institution_id": i.institution_id,
                        "canonical_name": i.canonical_name,
                        "institution_type": i.institution_type,
                        "english_name": i.english_name,
                        "active": i.active,
                    }
                    for i in institutions
                ],
                use_container_width=True,
            )
        else:
            st.info("등록된 금융기관이 없습니다. 위 버튼으로 샘플을 추가하거나 아래에서 직접 추가하세요.")

        st.subheader("금융기관 추가")
        with st.form("add_institution_form"):
            canonical_name = st.text_input("표준 명칭 (필수)")
            institution_type = st.selectbox("유형", INSTITUTION_TYPES)
            english_name = st.text_input("영문명 (선택)")
            keywords = st.text_input("금융 관련 키워드, 쉼표로 구분 (선택)")
            negative_keywords = st.text_input("혼동 방지 키워드, 쉼표로 구분 (선택)")
            submitted = st.form_submit_button("추가")
            if submitted:
                if not canonical_name.strip():
                    st.error("표준 명칭은 필수입니다.")
                else:
                    add_institution(
                        session,
                        canonical_name=canonical_name.strip(),
                        institution_type=institution_type,
                        english_name=english_name.strip() or None,
                        keywords=keywords.strip() or None,
                        negative_keywords=negative_keywords.strip() or None,
                    )
                    st.success(f"'{canonical_name}'을 추가했습니다.")

        if institutions:
            st.subheader("활성/비활성 전환")
            options = {f"{i.canonical_name} (id={i.institution_id}, active={i.active})": i for i in institutions}
            selected_label = st.selectbox("기관 선택", list(options.keys()), key="toggle_institution_select")
            target = options[selected_label]
            if st.button("활성/비활성 전환하기"):
                set_institution_active(session, target.institution_id, not target.active)
                st.success(f"'{target.canonical_name}'을 active={not target.active}로 변경했습니다.")
    except Exception as e:
        st.error(f"처리 중 오류가 발생했습니다: {e}")
    finally:
        session.close()


def page_alias_master():
    st.title(PAGE_ALIASES)
    if not _show_db_connection_banner():
        return

    session = get_session()
    try:
        init_db(get_engine())

        institutions = list_institutions(session)
        if not institutions:
            st.info(f"먼저 '{PAGE_INSTITUTIONS}'에서 금융기관을 추가하세요.")
            return

        options = {i.canonical_name: i for i in institutions}
        selected_name = st.selectbox("금융기관 선택", list(options.keys()))
        institution = options[selected_name]

        aliases = list_aliases(session, institution.institution_id)
        st.subheader(f"'{selected_name}'의 별칭 ({len(aliases)}개)")
        if aliases:
            st.dataframe(
                [
                    {
                        "alias_id": a.alias_id,
                        "alias_text": a.alias_text,
                        "alias_type": a.alias_type,
                        "active": a.active,
                    }
                    for a in aliases
                ],
                use_container_width=True,
            )
        else:
            st.info("등록된 별칭이 없습니다.")

        st.subheader("별칭 추가")
        with st.form("add_alias_form"):
            alias_text = st.text_input("별칭 (필수)")
            alias_type = st.selectbox("유형", ["ALIAS", "ABBREVIATION", "ENGLISH", "TYPO"])
            submitted = st.form_submit_button("추가")
            if submitted:
                if not alias_text.strip():
                    st.error("별칭은 필수입니다.")
                else:
                    add_alias(session, institution.institution_id, alias_text.strip(), alias_type=alias_type)
                    st.success(f"'{alias_text}'를 '{selected_name}'의 별칭으로 추가했습니다.")

        if aliases:
            st.subheader("활성/비활성 전환")
            alias_options = {f"{a.alias_text} (id={a.alias_id}, active={a.active})": a for a in aliases}
            selected_alias_label = st.selectbox("별칭 선택", list(alias_options.keys()), key="toggle_alias_select")
            target_alias = alias_options[selected_alias_label]
            if st.button("별칭 활성/비활성 전환하기"):
                set_alias_active(session, target_alias.alias_id, not target_alias.active)
                st.success(f"'{target_alias.alias_text}'를 active={not target_alias.active}로 변경했습니다.")
    except Exception as e:
        st.error(f"처리 중 오류가 발생했습니다: {e}")
    finally:
        session.close()


def page_database_status():
    st.title(PAGE_SAVED_RUNS)
    connected, message = check_connection()

    if connected:
        st.success("Connected")
    else:
        st.error("Not Connected")
        st.caption(message)
        st.info("README.md의 'PostgreSQL 연결 방법'을 참고해서 .env의 DATABASE_URL을 설정하세요.")
        return

    session = get_session()
    try:
        counts = get_db_counts(session)
        col1, col2 = st.columns(2)
        col1.metric("등록된 금융기관 수", counts["institution_count"])
        col2.metric("등록된 별칭 수", counts["alias_count"])

        runs = list_processing_runs(session, limit=1000)
        col3, col4, col5 = st.columns(3)
        col3.metric("Processing Run 수", len(runs))
        col4.metric("Human Review 수", count_human_reviews(session))
        col5.metric("Feedback Label 수", count_feedback_labels(session))

        if runs:
            st.subheader("최근 실행 이력 (최대 20개)")
            st.dataframe(
                [
                    {
                        "run_id": r.run_id,
                        "file_name": r.file_name,
                        "file_type": r.file_type,
                        "total_rows": r.total_rows,
                        "status": r.status,
                        "processing_seconds": float(r.processing_seconds) if r.processing_seconds else None,
                        "created_at": r.created_at,
                    }
                    for r in runs[:20]
                ],
                use_container_width=True,
            )

            st.subheader("저장된 실행 불러오기 / 삭제")
            st.caption(
                "예전에 정규화까지 실행했던 결과를 다시 불러와서 Human Review를 이어서 할 수 있습니다. "
                "브라우저를 껐다 켜거나 서버를 재시작해도 PostgreSQL에는 남아있으니, 분개장을 다시 "
                "올리고 정규화를 처음부터 다시 돌릴 필요가 없습니다. 다만 거래처명·정규화 결과·검토 "
                "상태만 저장되어 있고, 원본 분개장의 금액/날짜 같은 다른 컬럼은 저장되지 않으므로 "
                "완전성 비교의 금액 합계처럼 원본 컬럼이 필요한 기능은 불러온 결과에서는 동작하지 않습니다."
            )
            run_options = {
                f"run_id={r.run_id} | {r.file_name} | {r.total_rows:,}행 | {r.status} | {r.created_at:%Y-%m-%d %H:%M}": r
                for r in runs[:20]
            }
            selected_label = st.selectbox("실행 선택", list(run_options.keys()), key="saved_run_select")
            selected_run = run_options[selected_label]

            col_load, col_delete = st.columns(2)
            with col_load:
                if st.button("이 실행 불러오기"):
                    with st.spinner("불러오는 중..."):
                        loaded_df = load_run_as_dataframe(session, selected_run.run_id)
                    if loaded_df.height == 0:
                        st.warning("이 실행에 저장된 결과가 없습니다.")
                    else:
                        st.session_state.normalized_df = loaded_df
                        st.session_state.current_run_id = selected_run.run_id
                        st.session_state.source_file_name = selected_run.file_name
                        st.session_state.source_file_type = selected_run.file_type
                        st.session_state.excel_bytes = None
                        st.success(
                            f"run_id={selected_run.run_id} 불러왔습니다 ({loaded_df.height:,}행). "
                            f"'{PAGE_REVIEW}'이나 '{PAGE_NORMALIZE}'에서 이어서 보실 수 있습니다."
                        )
            with col_delete:
                if st.button("이 실행 삭제", type="secondary"):
                    deleted = delete_processing_run(session, selected_run.run_id)
                    if st.session_state.current_run_id == selected_run.run_id:
                        st.session_state.current_run_id = None
                    st.success(f"run_id={selected_run.run_id} 삭제했습니다 (정규화 결과 {deleted:,}건 포함).")
                    st.rerun()
    finally:
        session.close()


def page_feedback():
    st.title(PAGE_FEEDBACK)
    st.caption(
        "Human Review에서 사용자가 확정한 라벨을 모아둔 목록입니다. 향후 모델 개선(재학습/평가)에 "
        "사용할 수 있는 데이터를 쌓아두는 것이 목적이며, 지금 버전에서 이 데이터로 모델을 자동으로 "
        "다시 학습시키는 기능은 없습니다 (계획서에서도 이 범위까지만 요구함)."
    )
    if not _show_db_connection_banner():
        return

    session = get_session()
    try:
        from sqlalchemy import select

        from src.database.models import FeedbackLabel

        labels = list(session.scalars(select(FeedbackLabel).order_by(FeedbackLabel.created_at.desc()).limit(200)))
    finally:
        session.close()

    st.write(f"누적된 Feedback Label: {len(labels)}건 (최대 200건 표시)")
    if labels:
        st.dataframe(
            [
                {
                    "label_id": l.label_id,
                    "original_expression": l.original_expression,
                    "context_text": l.context_text,
                    "model_prediction": l.model_prediction,
                    "confirmed_label": l.confirmed_label,
                    "source_review_id": l.source_review_id,
                    "created_at": l.created_at,
                }
                for l in labels
            ],
            use_container_width=True,
        )
    else:
        st.info("아직 쌓인 Feedback Label이 없습니다. '직접 확인'에서 판단을 반영하면 여기에 쌓입니다.")


def page_company_list():
    st.title(PAGE_COMPANY)
    st.write(
        "회사가 '우리 회사는 이 금융기관들과 거래한다'고 제출한 목록을 올리세요. 보통 금융기관 "
        "이름만 적힌 짧은 파일입니다 (분개장과는 다른 파일입니다)."
    )
    _technical_note(
        "이 목록도 분개장과 같은 정규화 파이프라인(FAST PATH + Embedding, 문맥 없음)으로 "
        "표준 금융기관명으로 바꾼 뒤 비교합니다. 실제 고객 데이터는 샘플 폴더에 넣지 마세요."
    )

    uploaded = st.file_uploader(
        "회사 제출 목록 파일", type=settings["file_upload"]["allowed_extensions"], key="company_uploader"
    )
    if uploaded is not None:
        try:
            df = load_journal_file(uploaded)
        except Exception as e:
            st.error(f"파일을 읽는 중 오류가 발생했습니다: {e}")
        else:
            st.session_state.company_df = df
            st.session_state.company_column = None
            st.session_state.company_result_df = None
            st.session_state.completeness_result = None
            st.success(f"{uploaded.name} 을(를) 불러왔습니다 ({df.height:,}줄).")
            if df.height > 1000:
                st.warning(
                    f"{df.height:,}줄이나 됩니다 — 회사가 제출하는 금융기관 목록은 보통 "
                    "몇 건~몇백 건 수준입니다. 분개장 파일을 잘못 올리신 건 아닌지 확인해보세요. "
                    f"분개장은 '{PAGE_UPLOAD}'에 올리는 파일입니다."
                )

    df = st.session_state.company_df
    if df is None:
        st.caption("연습용으로는 아래 버튼으로 가상의 목록을 만들 수 있습니다 (KB국민은행을 일부러 빼 둔 목록).")
        if st.button("연습용 목록 만들기"):
            sample_df = pl.DataFrame({"institution_name": ["NH농협은행", "신한은행"]})
            st.session_state.company_df = sample_df
            st.session_state.company_column = "institution_name"
            st.session_state.company_result_df = None
            st.session_state.completeness_result = None
            st.success(f"연습용 목록을 만들었습니다. 다음 단계 '{PAGE_COMPLETENESS}'으로 가세요.")
        return

    st.subheader("불러온 내용")
    st.dataframe(df.head(settings["app"]["max_preview_rows"]), use_container_width=True)

    columns = df.columns
    default_index = columns.index(st.session_state.company_column) if st.session_state.company_column in columns else 0
    selected_column = st.selectbox("금융기관 이름이 적힌 열", columns, index=default_index)
    st.session_state.company_column = selected_column
    st.caption(
        f"'{selected_column}' 열의 금융기관 {df[selected_column].n_unique()}개를 사용합니다. "
        f"다음 단계 '{PAGE_COMPLETENESS}'으로 가세요."
    )


def page_completeness():
    st.title(PAGE_COMPLETENESS)
    st.write(
        "회사 제출 목록과 분개장을 비교해서, **분개장에는 거래가 있는데 회사 목록에는 빠진 "
        "금융기관**을 찾아 보여줍니다. 누락이 확정된 것이 아니라 추가로 검토할 후보이며, "
        "최종 판단은 감사인이 합니다."
    )
    _technical_note(
        "A = 회사 제출 금융기관 목록, B = 분개장에서 발견된 금융기관(review_status가 AUTO 또는 "
        "HUMAN인 것만). 추가 검토 후보 = B - A, 양쪽 모두 있음 = A ∩ B, 회사 목록에만 있음 = A - B."
    )

    journal_df = st.session_state.normalized_df
    company_df = st.session_state.company_df
    company_column = st.session_state.company_column

    if journal_df is None:
        st.info(f"먼저 '{PAGE_NORMALIZE}'을 실행하세요.")
        return
    if company_df is None or not company_column:
        st.info(f"먼저 '{PAGE_COMPANY}'에서 목록을 올리세요.")
        return

    if not _show_db_connection_banner():
        return

    threshold = get_fuzzy_auto_threshold()
    embedding_floor = get_context_rerank_embedding_floor()
    amount_column = st.session_state.column_mapping.get("amount")

    if st.button("비교 시작"):
        session = get_session()
        try:
            init_db(get_engine())
            institutions = list_institutions_with_aliases(session, active_only=True)
        finally:
            session.close()

        if not institutions:
            st.warning(f"등록된 금융기관이 없습니다. 관리자 메뉴의 '{PAGE_INSTITUTIONS}'에서 먼저 등록하세요.")
            return

        with st.spinner("비교하는 중..."):
            company_result_df, embedding_error = normalize_company_list(
                company_df, company_column, institutions, threshold, embedding_floor
            )
        st.session_state.company_result_df = company_result_df
        if embedding_error:
            st.warning(embedding_error)

        result = compare_completeness(company_result_df, journal_df, company_column)
        st.session_state.completeness_result = result

        run_id = st.session_state.current_run_id
        if run_id is not None:
            name_to_institution = {i.canonical_name: i for i in institutions}
            all_names = sorted(set(result["both"]) | set(result["additional_candidates"]) | set(result["company_only"]))
            summary_df = summarize_journal_by_institution(journal_df, all_names, amount_column)
            summary_by_name = {r["canonical_institution"]: r for r in summary_df.to_dicts()}

            rows = []
            for name in all_names:
                institution = name_to_institution.get(name)
                summary = summary_by_name.get(name, {})
                if name in result["additional_candidates"]:
                    status = "ADDITIONAL_CANDIDATE"
                elif name in result["company_only"]:
                    status = "COMPANY_ONLY_NOT_FOUND"
                else:
                    status = "MATCHED"
                rows.append(
                    {
                        "institution_id": institution.institution_id if institution else None,
                        "canonical_name": name,
                        "company_list_exists": name in result["both"] or name in result["company_only"],
                        "journal_detected": name in result["both"] or name in result["additional_candidates"],
                        "journal_count": summary.get("journal_count", 0),
                        "total_amount": summary.get("total_amount"),
                        "review_status": status,
                    }
                )
            session = get_session()
            try:
                save_completeness_results(session, run_id, rows)
                st.caption("비교 결과를 저장했습니다.")
            except Exception as e:
                st.warning(f"비교 결과를 저장하지 못했습니다: {e}")
            finally:
                session.close()

    result = st.session_state.completeness_result
    if result is None:
        return

    col1, col2, col3 = st.columns(3)
    col1.metric("회사 목록에 없음 (추가 검토 후보)", len(result["additional_candidates"]))
    col2.metric("양쪽 모두 있음", len(result["both"]))
    col3.metric("회사 목록에만 있음", len(result["company_only"]))

    if result["unidentified_in_company_list"]:
        st.warning(f"회사 제출 목록에서 어떤 금융기관인지 알아보지 못한 이름: {result['unidentified_in_company_list']}")

    st.subheader("추가 검토 후보 — 분개장에는 있지만 회사 목록에 없는 금융기관")
    if not result["additional_candidates"]:
        st.success("추가 검토 후보가 없습니다.")
    else:
        summary_df = summarize_journal_by_institution(journal_df, result["additional_candidates"], amount_column)
        summary_labels = {
            "canonical_institution": "금융기관",
            "journal_count": "분개 줄 수",
            "description_only_count": "그중 적요에만 나온 줄",
            "total_amount": "금액 합계",
        }
        st.dataframe(
            summary_df.rename({k: v for k, v in summary_labels.items() if k in summary_df.columns}),
            use_container_width=True,
            hide_index=True,
        )

        # 감사인이 직접 볼 수 있도록 해당 금융기관의 분개장 원본 줄을 보여준다.
        added_cols = set(RESULT_FIELDS) | {"detected_expression", "context_text", "institution_type"}
        detail_columns = [c for c in journal_df.columns if c not in added_cols]
        selected = st.selectbox("분개 내용 보기", result["additional_candidates"])
        if selected:
            detail = get_institution_detail_rows(journal_df, selected, detail_columns).rename(
                JOURNAL_DISPLAY_LABELS, strict=False
            )
            st.dataframe(detail, use_container_width=True, hide_index=True)

    with st.expander(f"양쪽 모두 있음 ({len(result['both'])}개)"):
        st.write(", ".join(result["both"]) or "없음")

    with st.expander(f"회사 목록에만 있음 — 분개장에서 거래가 발견되지 않음 ({len(result['company_only'])}개)"):
        st.write(", ".join(result["company_only"]) or "없음")

    st.subheader("Excel로 내려받기")
    additional_df = summarize_journal_by_institution(journal_df, result["additional_candidates"], amount_column)
    excel_bytes = build_excel_report(
        {
            "Additional_Candidates": additional_df,
            "Matched_Both": pl.DataFrame({"canonical_institution": result["both"]}),
            "Company_Only": pl.DataFrame({"canonical_institution": result["company_only"]}),
        }
    )
    st.download_button(
        "Excel 내려받기",
        data=excel_bytes,
        file_name="completeness_result.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def page_model_performance():
    st.title(PAGE_MODEL_PERF)
    st.caption(
        "완전히 가상의 라벨링된 평가 데이터셋(26건, src/evaluation.py)으로 4가지 구성을 비교합니다. "
        "여기 나오는 수치는 이 가상 데이터셋에 대한 실제 계산값이며, 공식 성능 지표나 감사기준이 "
        "아닙니다. 실제 데이터에서는 다른 값이 나올 수 있습니다."
    )

    if not _show_db_connection_banner():
        return

    if st.button("성능 평가 실행"):
        session = get_session()
        try:
            init_db(get_engine())
            institutions = list_institutions_with_aliases(session, active_only=True)
        finally:
            session.close()

        if not institutions:
            st.warning(f"등록된 금융기관이 없습니다. 관리자 메뉴의 '{PAGE_INSTITUTIONS}'에서 먼저 등록하세요.")
            return

        threshold = get_fuzzy_auto_threshold()
        embedding_floor = get_context_rerank_embedding_floor()
        with st.spinner("4가지 구성으로 평가 실행 중..."):
            results = run_all_variants(institutions, threshold, embedding_floor)
        st.session_state.model_performance_results = results

    results = st.session_state.get("model_performance_results")
    if not results:
        return

    rows = []
    for variant_name, metrics in results.items():
        row = {"variant": variant_name}
        row.update({k: v for k, v in metrics.items() if k != "embedding_error"})
        rows.append(row)
    st.dataframe(pl.DataFrame(rows), use_container_width=True)

    st.caption(
        "false_normalization_rate = 자동 확정(AUTO/HUMAN)한 것 중 실제로 잘못된 비율입니다. "
        "coverage가 높아도 false_normalization_rate가 높다면 위험한 구성입니다 — 이 프로젝트는 "
        "자동처리율보다 이 값을 낮추는 것을 더 중요하게 봅니다."
    )

    excel_bytes = build_excel_report({"Model_Performance": pl.DataFrame(rows)})
    st.download_button(
        "모델 성능 결과 Excel 다운로드",
        data=excel_bytes,
        file_name="model_performance.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def page_processing_performance():
    st.title(PAGE_PROC_PERF)
    st.caption(
        "가상 샘플 데이터로 대용량 처리 시간을 실제로 측정합니다. 측정하지 못한 값은 표시하지 "
        "않습니다 — 임의의 수치를 만들어내지 않습니다."
    )

    if not _show_db_connection_banner():
        return

    n_rows = st.number_input("생성할 행 수", min_value=1000, max_value=1_000_000, value=10000, step=1000)
    use_embedding = st.checkbox("Embedding(AI PATH) 포함", value=True, key="perf_use_embedding")

    if st.button("대용량 처리 성능 테스트 실행"):
        session = get_session()
        try:
            init_db(get_engine())
            institutions = list_institutions_with_aliases(session, active_only=True)
        finally:
            session.close()

        if not institutions:
            st.warning(f"등록된 금융기관이 없습니다. 관리자 메뉴의 '{PAGE_INSTITUTIONS}'에서 먼저 등록하세요.")
            return

        threshold = get_fuzzy_auto_threshold()
        embedding_floor = get_context_rerank_embedding_floor()

        t0 = time.perf_counter()
        with st.spinner(f"{n_rows:,}행 가상 데이터 생성 중..."):
            perf_df = generate_synthetic_journal(n_rows=int(n_rows))
        t1 = time.perf_counter()

        mapping = {"vendor": "거래처", "description": "적요", "account": "계정과목", "counter_account": "상대계정"}
        perf_df = build_context_text(perf_df, mapping)
        t2 = time.perf_counter()

        unique_pairs = perf_df.select(["거래처", "context_text"]).unique().height

        with st.spinner("정규화 실행 중... (Embedding 최초 실행 시 모델 다운로드로 시간이 걸릴 수 있음)"):
            result_df, embedding_error = apply_normalization(
                perf_df,
                "거래처",
                institutions,
                threshold,
                use_embedding=use_embedding,
                context_column="context_text",
                embedding_floor=embedding_floor,
            )
        t3 = time.perf_counter()

        method_counts = {r["normalization_method"]: r["len"] for r in result_df.group_by("normalization_method").len().to_dicts()}
        manual_review_count = result_df.filter(pl.col("review_status") == "NEEDS_REVIEW").height

        perf_result = {
            "n_rows": int(n_rows),
            "generation_seconds": t1 - t0,
            "context_text_seconds": t2 - t1,
            "normalization_seconds": t3 - t2,
            "total_seconds": t3 - t0,
            "unique_pairs": unique_pairs,
            "cache_hit_count": int(n_rows) - unique_pairs,
            "method_counts": method_counts,
            "manual_review_count": manual_review_count,
            "embedding_error": embedding_error,
        }
        st.session_state.processing_performance_result = perf_result

        session = get_session()
        try:
            run = start_processing_run(session, f"perf_test_{n_rows}rows.csv", "synthetic", int(n_rows))
            add_performance_log(
                session,
                run.run_id,
                total_rows=int(n_rows),
                fast_path_count=method_counts.get("EXACT", 0),
                alias_count=method_counts.get("ALIAS", 0),
                fuzzy_count=method_counts.get("FUZZY", 0),
                embedding_count=method_counts.get("EMBEDDING", 0),
                context_rerank_count=method_counts.get("CONTEXT_RERANK", 0),
                manual_review_count=manual_review_count,
                unresolved_count=method_counts.get("UNRESOLVED", 0),
                cache_hit_count=int(n_rows) - unique_pairs,
                processing_seconds=t3 - t2,
            )
            complete_processing_run(session, run.run_id, processing_seconds=t3 - t0)
            st.caption(f"처리 성능 로그를 PostgreSQL(run_id={run.run_id})에 저장했습니다.")
        except Exception as e:
            st.warning(f"처리 성능 로그를 PostgreSQL에 저장하지 못했습니다: {e}")
        finally:
            session.close()

    perf_result = st.session_state.get("processing_performance_result")
    if not perf_result:
        return

    if perf_result["embedding_error"]:
        st.warning(perf_result["embedding_error"])

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("행 수", f"{perf_result['n_rows']:,}")
    col2.metric("고유 (거래처,문맥) 조합", f"{perf_result['unique_pairs']:,}")
    col3.metric("Cache로 재사용된 행", f"{perf_result['cache_hit_count']:,}")
    col4.metric("검토 필요 건수", f"{perf_result['manual_review_count']:,}")

    col5, col6, col7, col8 = st.columns(4)
    col5.metric("샘플 생성 시간", f"{perf_result['generation_seconds']:.3f}초")
    col6.metric("context_text 생성 시간", f"{perf_result['context_text_seconds']:.3f}초")
    col7.metric("정규화 처리 시간", f"{perf_result['normalization_seconds']:.3f}초")
    col8.metric("전체 시간", f"{perf_result['total_seconds']:.3f}초")

    st.subheader("처리 방법별 건수 (실제 계산값)")
    st.dataframe(
        pl.DataFrame({"method": list(perf_result["method_counts"].keys()), "count": list(perf_result["method_counts"].values())}),
        use_container_width=True,
    )
    st.caption(
        "고유 (거래처, 문맥) 조합 수가 전체 행 수보다 훨씬 적다는 것은, 실제로 같은 표현을 "
        "반복해서 재계산하지 않고 있다는 뜻입니다 (Polars join으로 broadcast)."
    )


PAGE_FUNCTIONS = {
    PAGE_UPLOAD: page_upload,
    PAGE_MAPPING: page_column_mapping,
    PAGE_NORMALIZE: page_normalization,
    PAGE_REVIEW: page_human_review,
    PAGE_COMPANY: page_company_list,
    PAGE_COMPLETENESS: page_completeness,
    PAGE_DASHBOARD: page_dashboard,
    PAGE_SAVED_RUNS: page_database_status,
    PAGE_INSTITUTIONS: page_institution_master,
    PAGE_ALIASES: page_alias_master,
    PAGE_FEEDBACK: page_feedback,
    PAGE_MODEL_PERF: page_model_performance,
    PAGE_PROC_PERF: page_processing_performance,
}
PAGE_FUNCTIONS[page]()
