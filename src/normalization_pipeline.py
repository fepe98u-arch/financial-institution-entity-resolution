"""정규화 파이프라인: FAST PATH -> AI PATH(Embedding) -> Context Reranking.

300,000행을 Python으로 한 줄씩 반복하지 않는다. FAST PATH는 거래처 표현의
고유값만 매칭하고, AI PATH는 FAST PATH가 확정 못한(UNRESOLVED) 표현의
(거래처, context_text) 고유 조합만 임베딩한다. 두 결과 모두 Polars join으로
전체 행에 broadcast한다.

Context Reranking은 context_text 컬럼이 있을 때만 동작한다 (없으면 Phase 4와
동일하게 Embedding 결과를 항상 '검토 필요'로만 남긴다). context_text가 있으면
src/context_reranker.py의 규칙(혼동 방지 키워드 거부권 등)을 적용해서, 조건을
만족하는 경우에만 자동 확정한다.
"""

import polars as pl
from rapidfuzz import fuzz

from src.alias_matcher import build_lookup_table, clean_vendor_name, match_exact_or_alias, normalize_for_matching
from src.candidate_retriever import build_alias_embedding_index, find_embedding_candidates
from src.description_scanner import add_description_mentions
from src.context_reranker import DEFAULT_EMBEDDING_FLOOR, evaluate_candidate, negative_keyword_hits
from src.fuzzy_matcher import find_fuzzy_candidates
from src.mutual_matcher import decide_mutual, match_mutual

RESULT_FIELDS = [
    "normalized_expression",
    "canonical_institution",
    "institution_id",
    "normalization_method",
    "top1_score",
    "top2_candidate",
    "top2_score",
    "score_margin",
    "review_status",
    "reason",
    "user_confirmed",
]


def _resolve_one(vendor_text: str, lookup, fuzzy_auto_threshold: float, assume_financial: bool = False) -> dict:
    cleaned = clean_vendor_name(vendor_text)
    exact = match_exact_or_alias(vendor_text, lookup) or match_exact_or_alias(cleaned, lookup)
    if exact is None and len(cleaned.split()) > 1:
        # 'KB국민은행 강남', '중국은행 서울'처럼 등록된 이름 뒤에 지역명만 붙은 경우
        exact = match_exact_or_alias(cleaned.split()[0], lookup)
    if exact is not None:
        method = "EXACT" if exact.match_source == "CANONICAL" else "ALIAS"
        reason = "Master 정확 일치" if method == "EXACT" else f"Alias Master 정확 일치 ({exact.match_text})"
        return {
            "normalized_expression": exact.match_text,
            "canonical_institution": exact.canonical_name,
            "institution_id": exact.institution_id,
            "normalization_method": method,
            "top1_score": 100.0,
            "top2_candidate": None,
            "top2_score": None,
            "score_margin": None,
            "review_status": "AUTO",
            "reason": reason,
            "user_confirmed": False,
        }

    mutual = match_mutual(vendor_text)
    if mutual is not None:
        confirmed, reason = decide_mutual(mutual.group, None, assume_financial)
        return {
            "normalized_expression": mutual.canonical_name,
            "canonical_institution": mutual.canonical_name,
            "institution_id": None,
            "normalization_method": "MUTUAL",
            "top1_score": None,
            "top2_candidate": None,
            "top2_score": None,
            "score_margin": None,
            "review_status": "AUTO" if confirmed else "NEEDS_REVIEW",
            "reason": reason,
            "user_confirmed": False,
        }

    candidates = find_fuzzy_candidates(cleaned, lookup, limit=2)
    if not candidates:
        return {
            "normalized_expression": None,
            "canonical_institution": None,
            "institution_id": None,
            "normalization_method": "UNRESOLVED",
            "top1_score": None,
            "top2_candidate": None,
            "top2_score": None,
            "score_margin": None,
            "review_status": "NEEDS_REVIEW",
            "reason": "등록된 금융기관 Master/Alias가 없어 비교할 후보가 없음",
            "user_confirmed": False,
        }

    top1 = candidates[0]
    top2 = candidates[1] if len(candidates) > 1 else None
    score_margin = (top1.score - top2.score) if top2 else None

    # 이름 전체가 threshold 이상 같고, 다른 기관 후보는 그만큼 가깝지 않을 때만 자동 확정한다.
    # (WRatio는 '삼성'과 '삼성생명'처럼 일부만 같아도 90점을 주므로 그것만으로는 확정하지 않는다.)
    clearly_best = top2 is None or top2.full_score < fuzzy_auto_threshold - 5
    if top1.full_score >= fuzzy_auto_threshold and clearly_best:
        return {
            "normalized_expression": top1.matched_text,
            "canonical_institution": top1.canonical_name,
            "institution_id": top1.institution_id,
            "normalization_method": "FUZZY",
            "top1_score": top1.score,
            "top2_candidate": top2.canonical_name if top2 else None,
            "top2_score": top2.score if top2 else None,
            "score_margin": score_margin,
            "review_status": "AUTO",
            "reason": (
                f"Fuzzy 유사도 {top1.score:.1f}점, 이름 전체 일치도 {top1.full_score:.1f}점 >= "
                f"threshold {fuzzy_auto_threshold:.1f}점"
            ),
            "user_confirmed": False,
        }

    return {
        "normalized_expression": None,
        "canonical_institution": None,
        "institution_id": None,
        "normalization_method": "UNRESOLVED",
        "top1_score": top1.score,
        "top2_candidate": top2.canonical_name if top2 else None,
        "top2_score": top2.score if top2 else None,
        "score_margin": score_margin,
        "review_status": "NEEDS_REVIEW",
        "reason": (
            f"Fuzzy 유사도 {top1.score:.1f}점, 이름 전체 일치도 {top1.full_score:.1f}점 — 이름이 일부만 같거나 "
            f"비슷한 다른 기관이 있어 확정하지 않음 (AI PATH로 이어짐)"
        ),
        "user_confirmed": False,
    }


def resolve_vendor_expressions(
    unique_vendor_texts: list[str], institutions, fuzzy_auto_threshold: float, assume_financial: bool = False
) -> dict[str, dict]:
    """고유 거래처 표현 목록에 대해 FAST PATH 매칭을 1회씩 수행한다."""
    lookup = build_lookup_table(institutions)
    return {text: _resolve_one(text, lookup, fuzzy_auto_threshold, assume_financial) for text in unique_vendor_texts}


# 거래처 이름이 어떤 기관 이름과 '글자로' 이 점수(rapidfuzz WRatio) 이상 비슷하면 그 기관과
# 관련 있을 수 있다고 본다. '신한은헹'(오타) vs '신한은행'이 75점이다.
# 실측: 이 Embedding 모델은 '테스트전자'→신용보증기금 0.924, '신한은헹'→우리금융캐피탈 0.948처럼
# 글자가 전혀 다른 이름에도 높은 점수를 준다. 그래서 AI 점수만으로는 '관련 있음'의 근거로 쓰지 않는다.
NAME_EVIDENCE_SCORE = 75.0


def _name_similarity(vendor_text: str, institution) -> float:
    """거래처 이름과 기관의 표준명/별칭 중 가장 비슷한 것의 글자 유사도 (0~100)."""
    if institution is None:
        return 0.0
    vendor = normalize_for_matching(clean_vendor_name(vendor_text))
    names = [institution.canonical_name] + [a.alias_text for a in getattr(institution, "aliases", []) if a.active]
    return max(fuzz.WRatio(vendor, normalize_for_matching(n)) for n in names)


def _resolve_ai_path_one(
    vendor_text: str,
    context_text: str | None,
    candidates,
    institutions_by_id: dict,
    embedding_floor: float,
    fuzzy_top=None,
) -> dict:
    if not candidates:
        return {
            "normalized_expression": None,
            "canonical_institution": None,
            "institution_id": None,
            "normalization_method": "UNRESOLVED",
            "top1_score": None,
            "top2_candidate": None,
            "top2_score": None,
            "score_margin": None,
            "review_status": "NEEDS_REVIEW",
            "reason": "등록된 금융기관 Master/Alias가 없어 비교할 후보가 없음",
            "user_confirmed": False,
        }

    top1 = candidates[0]
    top2 = candidates[1] if len(candidates) > 1 else None
    score_margin = (top1.score - top2.score) if top2 else None

    name_similarity = _name_similarity(vendor_text, institutions_by_id.get(top1.institution_id))
    if (
        name_similarity < NAME_EVIDENCE_SCORE
        and fuzzy_top is not None
        and fuzzy_top.score >= NAME_EVIDENCE_SCORE
        and fuzzy_top.institution_id != top1.institution_id
    ):
        # AI가 고른 기관은 이름이 전혀 다르고, 글자로 비슷한 기관이 따로 있다 (예: 오타 '신한은헹').
        # 사람에게는 글자로 비슷한 기관을 추천한다. 자동 확정은 하지 않는다.
        return {
            "normalized_expression": fuzzy_top.matched_text,
            "canonical_institution": fuzzy_top.canonical_name,
            "institution_id": fuzzy_top.institution_id,
            "normalization_method": "FUZZY",
            "top1_score": fuzzy_top.score,
            "top2_candidate": top1.canonical_name,
            "top2_score": None,
            "score_margin": None,
            "review_status": "NEEDS_REVIEW",
            "reason": (
                f"Fuzzy 유사도 {fuzzy_top.score:.1f}점 — 이름 글자가 비슷한 후보. AI 추천 '{top1.canonical_name}'"
                f"(Embedding {top1.score:.3f})은 이름 글자가 달라 2순위로 둠 (검토 필요)"
            ),
            "user_confirmed": False,
        }

    if context_text is not None:
        institution = institutions_by_id.get(top1.institution_id)
        if institution is None:
            method, confirmed = "CONTEXT_RERANK", False
            reason = "[Context Rerank] Master 정보를 찾을 수 없어 검토 필요"
        else:
            decision = evaluate_candidate(context_text, institution, top1.score, embedding_floor, score_margin)
            method, confirmed = "CONTEXT_RERANK", decision.confirmed
            reason = f"[Context Rerank] {decision.reason}"
            if confirmed and name_similarity < NAME_EVIDENCE_SCORE:
                # AI 점수와 문맥만 맞고 이름 글자는 전혀 다른 경우 — 자동 확정하지 않는다.
                confirmed = False
                reason += f" — 단, 이름 글자 유사도 {name_similarity:.1f}점으로 이름이 달라 검토 필요"
    else:
        method, confirmed = "EMBEDDING", False
        reason = (
            f"Embedding top1={top1.score:.3f}"
            + (f", top2={top2.score:.3f}" if top2 else "")
            + " — context_text가 없어 문맥 재평가를 하지 못함 (검토 필요)"
        )

    return {
        "normalized_expression": top1.matched_text,
        "canonical_institution": top1.canonical_name,
        "institution_id": top1.institution_id,
        "normalization_method": method,
        "top1_score": top1.score,
        "top2_candidate": top2.canonical_name if top2 else None,
        "top2_score": top2.score if top2 else None,
        "score_margin": score_margin,
        "review_status": "AUTO" if confirmed else "NEEDS_REVIEW",
        "reason": reason,
        "user_confirmed": False,
    }


def resolve_ai_path(
    pairs: list[tuple[str, str | None]], institutions, embedding_floor: float = DEFAULT_EMBEDDING_FLOOR
) -> dict[tuple[str, str | None], dict]:
    """(거래처, context_text) 고유 조합에 대해 Embedding(+가능하면 Context Rerank)을 1회씩 수행한다."""
    texts, owners, embeddings = build_alias_embedding_index(institutions)
    if embeddings is None:
        return {}

    unique_vendor_texts = list(dict.fromkeys(p[0] for p in pairs))
    candidates_by_text = find_embedding_candidates(unique_vendor_texts, texts, owners, embeddings, limit=2)
    institutions_by_id = {i.institution_id: i for i in institutions}
    lookup = build_lookup_table(institutions)
    fuzzy_top_by_text = {}
    for text in unique_vendor_texts:
        fuzzy = find_fuzzy_candidates(clean_vendor_name(text), lookup, limit=1)
        fuzzy_top_by_text[text] = fuzzy[0] if fuzzy else None

    return {
        (vendor_text, context_text): _resolve_ai_path_one(
            vendor_text,
            context_text,
            candidates_by_text.get(vendor_text, []),
            institutions_by_id,
            embedding_floor,
            fuzzy_top_by_text.get(vendor_text),
        )
        for vendor_text, context_text in pairs
    }


def _apply_fuzzy_negative_keyword_veto(
    result: pl.DataFrame, vendor_column: str, context_column: str, institutions
) -> pl.DataFrame:
    """Fuzzy로 자동 확정된 결과라도, 문맥에 혼동 방지 키워드가 있으면 검토 필요로 되돌린다.

    FAST PATH의 Fuzzy 단계는 문맥을 보지 않는다. 그런데 "농협"처럼 짧은 표현은
    "NH농협" 별칭과 rapidfuzz 유사도가 90점(threshold)까지 나올 수 있어, 문맥이
    "농산물 구매"인 경우에도 자동 확정될 위험이 있다. 이 안전장치가 그것을 막는다.
    EXACT/ALIAS(완전히 같은 표현으로 확정)에는 적용하지 않는다 — 그 정도로
    명확한 표현이 혼동 방지 키워드가 있는 문맥에서 나올 가능성은 낮고, 명백한
    표현은 빠르게 확정한다는 FAST PATH 원칙을 지키기 위함이다.
    """
    fuzzy_auto = (pl.col("normalization_method") == "FUZZY") & (pl.col("review_status") == "AUTO")
    candidates_df = result.filter(fuzzy_auto).select([vendor_column, context_column, "institution_id"]).unique()
    if candidates_df.height == 0:
        return result

    institutions_by_id = {i.institution_id: i for i in institutions}
    veto_rows = []
    for vendor_text, context_text, institution_id in candidates_df.iter_rows():
        institution = institutions_by_id.get(institution_id)
        if institution is None:
            continue
        hits = negative_keyword_hits(context_text, institution)
        if hits:
            veto_rows.append(
                {
                    vendor_column: vendor_text,
                    context_column: context_text,
                    "review_status__veto": "NEEDS_REVIEW",
                    "reason__veto": (
                        f"[안전장치] Fuzzy로 '{institution.canonical_name}' 자동 확정됐으나 "
                        f"문맥에 혼동 방지 키워드 {hits} 포함 → 검토 필요로 전환"
                    ),
                }
            )

    if not veto_rows:
        return result

    veto_df = pl.DataFrame(veto_rows)
    result = result.join(veto_df, on=[vendor_column, context_column], how="left")
    result = result.with_columns(
        [
            pl.when(pl.col("review_status__veto").is_not_null())
            .then(pl.col("review_status__veto"))
            .otherwise(pl.col("review_status"))
            .alias("review_status"),
            pl.when(pl.col("review_status__veto").is_not_null())
            .then(pl.col("reason__veto"))
            .otherwise(pl.col("reason"))
            .alias("reason"),
        ]
    )
    return result.drop(["review_status__veto", "reason__veto"])


def _apply_mutual_context_rule(
    result: pl.DataFrame, vendor_column: str, context_column: str, assume_financial: bool
) -> pl.DataFrame:
    """조합 이름(MUTUAL)으로 찾은 결과를 (거래처, 문맥) 조합마다 문맥 규칙으로 다시 판단한다.

    FAST PATH는 거래처 이름만 보므로, 'OO농협 + 농산물 구매'(구매처)와 'OO농협 + 대출이자'
    (금융기관)를 여기서 나눈다.
    """
    is_mutual = pl.col("normalization_method") == "MUTUAL"
    pairs_df = result.filter(is_mutual).select([vendor_column, context_column]).unique()
    if pairs_df.height == 0:
        return result

    rows = []
    for vendor_text, context_text in pairs_df.iter_rows():
        mutual = match_mutual(vendor_text)
        if mutual is None:
            continue
        confirmed, reason = decide_mutual(mutual.group, context_text or "", assume_financial)
        rows.append(
            {
                vendor_column: vendor_text,
                context_column: context_text,
                "review_status__mutual": "AUTO" if confirmed else "NEEDS_REVIEW",
                "reason__mutual": reason,
            }
        )
    if not rows:
        return result

    result = result.join(pl.DataFrame(rows), on=[vendor_column, context_column], how="left")
    has_decision = pl.col("review_status__mutual").is_not_null()
    result = result.with_columns(
        [
            pl.when(has_decision).then(pl.col("review_status__mutual")).otherwise(pl.col("review_status")).alias("review_status"),
            pl.when(has_decision).then(pl.col("reason__mutual")).otherwise(pl.col("reason")).alias("reason"),
        ]
    )
    return result.drop(["review_status__mutual", "reason__mutual"])


def _apply_normalization_inner(
    df: pl.DataFrame,
    vendor_column: str,
    institutions,
    fuzzy_auto_threshold: float,
    use_embedding: bool = True,
    context_column: str | None = None,
    embedding_floor: float = DEFAULT_EMBEDDING_FLOOR,
    assume_financial: bool = False,
) -> tuple[pl.DataFrame, str | None]:
    """apply_normalization의 본체 (일반 거래처 제외 전 단계). 인자는 apply_normalization과 같다."""
    unique_texts = [t for t in df.select(pl.col(vendor_column).unique()).to_series().to_list() if t is not None]
    resolved = resolve_vendor_expressions(unique_texts, institutions, fuzzy_auto_threshold, assume_financial)

    fast_mapping_df = pl.DataFrame(
        {
            vendor_column: unique_texts,
            **{field: [resolved[t][field] for t in unique_texts] for field in RESULT_FIELDS},
        }
    )
    result = df.join(fast_mapping_df, on=vendor_column, how="left")
    result = result.with_columns(pl.col(vendor_column).alias("detected_expression"))

    has_context = context_column is not None and context_column in result.columns
    pair_cols = [vendor_column, context_column] if has_context else [vendor_column]

    if has_context:
        result = _apply_fuzzy_negative_keyword_veto(result, vendor_column, context_column, institutions)
        result = _apply_mutual_context_rule(result, vendor_column, context_column, assume_financial)

    if not use_embedding:
        return result, None

    unresolved_pairs_df = result.filter(pl.col("normalization_method") == "UNRESOLVED").select(pair_cols).unique()
    if unresolved_pairs_df.height == 0:
        return result, None

    if has_context:
        pairs = list(unresolved_pairs_df.iter_rows())
    else:
        pairs = [(row[0], None) for row in unresolved_pairs_df.iter_rows()]

    try:
        ai_results = resolve_ai_path(pairs, institutions, embedding_floor)
    except Exception as e:  # 모델 다운로드 실패, 인터넷 없음 등
        return result, f"Embedding 모델을 사용할 수 없어 FAST PATH 결과만 사용합니다: {e}"

    if not ai_results:
        return result, None

    ai_rows = []
    for (vendor_text, context_text), fields in ai_results.items():
        row = {vendor_column: vendor_text}
        if has_context:
            row[context_column] = context_text
        row.update(fields)
        ai_rows.append(row)

    ai_df = pl.DataFrame(ai_rows).rename({field: f"{field}__ai" for field in RESULT_FIELDS})
    result = result.join(ai_df, on=pair_cols, how="left")

    is_unresolved = pl.col("normalization_method") == "UNRESOLVED"
    result = result.with_columns(
        [
            pl.when(is_unresolved & pl.col(f"{field}__ai").is_not_null())
            .then(pl.col(f"{field}__ai"))
            .otherwise(pl.col(field))
            .alias(field)
            for field in RESULT_FIELDS
        ]
    )
    result = result.drop([f"{field}__ai" for field in RESULT_FIELDS])
    return result, None


# 거래처 이름에 이런 말이 있으면 목록에 없는 금융기관일 수 있으므로 버리지 않는다.
FINANCIAL_NAME_WORDS = [
    "은행", "증권", "보험", "생명", "화재", "손해", "캐피탈", "카드", "저축", "금고", "신협", "조합", "금융",
    "투자", "파이낸셜", "파이낸스", "리스", "대부", "펀드", "자산운용", "보증", "공제", "신탁", "뱅크",
    "BANK", "SECURITIES", "INSURANCE", "CAPITAL", "CARD", "FINANCE", "FINANCIAL", "LIFE", "TRUST",
]
# 적요/계정에 이런 말이 있으면 금융거래일 수 있으므로 버리지 않는다.
# ('예금'만으로는 판단하지 않는다 — 일반 대금 지급에도 상대계정 '보통예금'이 늘 붙기 때문.)
FINANCIAL_CONTEXT_WORDS = [
    "대출", "차입", "이자", "리스", "보험료", "보험금", "보증료", "정기예금", "적금", "예치", "펀드", "증권", "할부금융",
]
EXCLUDED_STATUS = "EXCLUDED"


def _has_name_evidence(vendor_text: str, lookup, fuzzy_auto_threshold: float) -> bool:
    """거래처 이름만 봐도 금융기관일 수 있는 근거가 있는지."""
    upper = vendor_text.upper()
    if any(word in upper for word in FINANCIAL_NAME_WORDS):
        return True
    if match_mutual(vendor_text) is not None:
        return True
    candidates = find_fuzzy_candidates(clean_vendor_name(vendor_text), lookup, limit=1)
    # 등록된 이름과 글자가 비슷함 (일부만 같은 '삼성', 오타 '신한은헹' 포함)
    return bool(candidates) and candidates[0].score >= NAME_EVIDENCE_SCORE


def _exclude_general_vendors(
    result: pl.DataFrame,
    vendor_column: str,
    context_column: str | None,
    institutions,
    fuzzy_auto_threshold: float,
) -> pl.DataFrame:
    """금융기관이라는 근거가 하나도 없는 일반 거래처를 '검토 필요'에서 빼서 제외(EXCLUDED)한다.

    사용자는 금융기관 목록만 필요하다. 근거가 하나라도 있으면(이름이 등록 기관과 글자로
    비슷함, 이름에 금융 단어, 조합 이름 형태, 문맥에 대출·이자 등) 남긴다 —
    목록에 없는 금융기관을 일반 거래처로 버리는 실수가 더 위험하기 때문이다.
    """
    needs_review = pl.col("review_status") == "NEEDS_REVIEW"
    if result.filter(needs_review).height == 0:
        return result

    lookup = build_lookup_table(institutions)
    vendors = result.filter(needs_review).select(pl.col(vendor_column).unique()).to_series().to_list()
    name_evidence = {v: _has_name_evidence(v, lookup, fuzzy_auto_threshold) for v in vendors if v is not None}
    evidence_df = pl.DataFrame(
        {vendor_column: list(name_evidence), "__name_evidence": list(name_evidence.values())},
        schema={vendor_column: result.schema[vendor_column], "__name_evidence": pl.Boolean},
    )
    result = result.join(evidence_df, on=vendor_column, how="left")

    context_evidence = (
        pl.col(context_column).fill_null("").str.contains("|".join(FINANCIAL_CONTEXT_WORDS))
        if context_column is not None and context_column in result.columns
        else pl.lit(False)
    )
    # AI(Embedding) 점수는 근거로 쓰지 않는다 — NAME_EVIDENCE_SCORE 주석의 실측 참고.
    is_general = (
        needs_review
        & pl.col("normalization_method").is_in(["UNRESOLVED", "EMBEDDING", "CONTEXT_RERANK", "FUZZY"])
        & ~pl.col("__name_evidence").fill_null(False)
        & ~context_evidence
    )
    result = result.with_columns(
        [
            pl.when(is_general).then(pl.lit(EXCLUDED_STATUS)).otherwise(pl.col("review_status")).alias("review_status"),
            pl.when(is_general)
            .then(pl.lit("일반 거래처로 제외 — 이름·문맥 어디에도 금융기관이라는 근거가 없음"))
            .otherwise(pl.col("reason"))
            .alias("reason"),
            pl.when(is_general).then(pl.lit(None)).otherwise(pl.col("canonical_institution")).alias("canonical_institution"),
            pl.when(is_general).then(pl.lit(None)).otherwise(pl.col("institution_id")).alias("institution_id"),
        ]
    )
    return result.drop("__name_evidence")


def apply_normalization(
    df: pl.DataFrame,
    vendor_column: str,
    institutions,
    fuzzy_auto_threshold: float,
    use_embedding: bool = True,
    context_column: str | None = None,
    embedding_floor: float = DEFAULT_EMBEDDING_FLOOR,
    assume_financial: bool = False,
    description_column: str | None = None,
) -> tuple[pl.DataFrame, str | None]:
    """df에 정규화 결과 컬럼을 추가한 새 DataFrame을 반환한다 (원본 컬럼 유지).

    description_column(적요)을 주면, 적요에 적힌 금융기관 이름도 찾아서
    mentioned_institutions 열에 붙인다 (예: 거래처 '가상상사', 적요 '하나은행 송금' → 하나은행).

    금융기관이라는 근거가 없는 일반 거래처는 review_status='EXCLUDED'로 빠진다
    (사람이 확인할 목록에 올리지 않음).

    assume_financial: 회사 제출 금융기관 목록처럼 금융기관 이름만 적힌 목록이면 True.
    지역농협처럼 구매처일 수도 있는 조합 이름도 금융기관으로 확정하고, 일반 거래처 제외도
    하지 않는다 (목록의 모든 이름이 금융기관이라고 보고 확인하게 한다).

    Returns: (결과 DataFrame, Embedding/Context Rerank 단계 에러 메시지 또는 None)
    """
    result, error = _apply_normalization_inner(
        df, vendor_column, institutions, fuzzy_auto_threshold, use_embedding, context_column, embedding_floor,
        assume_financial,
    )
    if not assume_financial:
        result = _exclude_general_vendors(result, vendor_column, context_column, institutions, fuzzy_auto_threshold)
    if description_column is not None and description_column in result.columns:
        result = add_description_mentions(result, description_column, institutions)
    return result, error


def build_persistable_rows(
    result_df: pl.DataFrame,
    institutions_by_id: dict,
    voucher_column: str | None = None,
    context_column: str | None = None,
) -> list[dict]:
    """normalization_results 테이블(Phase 6)에 저장할 행(dict) 목록을 만든다.

    voucher_column이 매핑되어 있으면 그 값을 original_row_id로 쓰고, 없으면
    행 순서 번호를 문자열로 쓴다. institution_type은 institutions_by_id로
    조회한다 (파이프라인 결과 자체에는 institution_type이 없기 때문).
    """
    rows = []
    for i, row in enumerate(result_df.to_dicts()):
        institution_id = row.get("institution_id")
        institution = institutions_by_id.get(institution_id) if institution_id is not None else None
        original_row_id = row.get(voucher_column) if voucher_column else None
        rows.append(
            {
                "original_row_id": str(original_row_id) if original_row_id is not None else str(i),
                "detected_expression": row.get("detected_expression"),
                "normalized_expression": row.get("normalized_expression"),
                "canonical_institution": row.get("canonical_institution"),
                "institution_id": institution_id,
                "institution_type": institution.institution_type if institution else None,
                "normalization_method": row.get("normalization_method"),
                "top1_score": row.get("top1_score"),
                "top2_candidate": row.get("top2_candidate"),
                "top2_score": row.get("top2_score"),
                "score_margin": row.get("score_margin"),
                "review_status": row.get("review_status"),
                "context_text": row.get(context_column) if context_column else None,
                "reason": row.get("reason"),
                "user_confirmed": bool(row.get("user_confirmed", False)),
            }
        )
    return rows
