"""'직접 확인' 화면에서 프로그램이 왜 헷갈렸는지를 회계사가 읽을 수 있는 말로 풀어준다.

정규화 결과의 점수/방법과 금융기관 Master의 키워드를 보고, context_reranker와
같은 규칙을 다시 적용해서 "왜 이 기관이 후보로 나왔나"와 "왜 자동으로 확정하지
않았나"를 문장으로 만든다. 판단 자체는 바꾸지 않는다 — 설명만 한다.
"""

from dataclasses import dataclass, field

from src.context_reranker import DEFAULT_MIN_SCORE_MARGIN, _matched_keywords
from src.mutual_matcher import match_mutual, mutual_keyword_hits

AI_METHODS = ("EMBEDDING", "CONTEXT_RERANK")


@dataclass
class ReviewExplanation:
    why_candidate: list[str] = field(default_factory=list)
    why_not_auto: list[str] = field(default_factory=list)
    hint: str | None = None


def _where(word: str, context_parts: list[str], field_labels: list[str] | None) -> str:
    """단어가 문맥의 어느 항목(적요/계정과목 등)에 있는지 알려준다."""
    if field_labels and len(field_labels) == len(context_parts):
        for label, part in zip(field_labels, context_parts):
            if word in part:
                return f"{label}('{part}')"
    return "문맥"


def explain_review_item(
    row: dict,
    institution,
    embedding_floor: float,
    institution_count: int,
    field_labels: list[str] | None = None,
    institution_names: list[str] | None = None,
) -> ReviewExplanation:
    """검토 필요 항목 하나에 대한 쉬운 설명을 만든다.

    row: 정규화 결과 한 줄 (detected_expression, canonical_institution, normalization_method,
         top1_score, top2_candidate, top2_score, context_text).
    institution: 추천된 기관의 Master 레코드 (keywords/negative_keywords 사용). 없으면 None.
    field_labels: context_text를 만든 항목 이름 순서 (예: ["거래처", "적요", "계정과목", "상대계정"]).
    """
    result = ReviewExplanation()
    expression = row.get("detected_expression") or ""
    candidate = row.get("canonical_institution")
    method = row.get("normalization_method")
    top1 = row.get("top1_score")
    top2_name = row.get("top2_candidate")
    top2 = row.get("top2_score")
    context_text = row.get("context_text") or ""
    context_parts = [p.strip() for p in context_text.split("|")] if context_text else []

    # 1) 왜 이 기관이 후보로 나왔나
    if not candidate:
        result.why_candidate.append("등록된 금융기관 중 비슷한 이름을 찾지 못했습니다.")
    elif method in ("EXACT", "ALIAS"):
        result.why_candidate.append(f"거래처 이름 '{expression}'이(가) '{candidate}'의 등록된 이름/별칭과 같습니다.")
    elif method == "FUZZY":
        score = f" (글자 비슷한 정도 {top1:.0f}/100점)" if top1 is not None else ""
        result.why_candidate.append(
            f"거래처 이름 '{expression}'이(가) '{candidate}'의 등록된 이름/별칭과 글자가 비슷합니다{score}."
        )
    elif method in AI_METHODS:
        pct = f" (비슷한 정도 {top1:.0%})" if top1 is not None else ""
        result.why_candidate.append(
            f"'{expression}'은(는) 등록된 이름·별칭 어디에도 없습니다. 그래서 AI가 이름 느낌이 "
            f"가장 가까운 기관을 골랐고, 그게 '{candidate}'입니다{pct}."
        )
        registered = f": {', '.join(institution_names)}" if institution_names else ""
        result.why_candidate.append(
            f"AI는 프로그램의 금융기관 목록({institution_count}개{registered}) 중에서 항상 하나를 "
            "'가장 가까운 기관'으로 골라 보여줍니다. 전혀 관계없는 이름이어도 마찬가지라, "
            "이름이 실제로 같다는 뜻은 아닙니다."
        )
        if top1 is not None and top1 < embedding_floor:
            result.why_candidate.append(f"비슷한 정도가 자동 확정 기준({embedding_floor:.0%})보다 낮습니다.")

    if method == "MUTUAL":
        return _explain_mutual(expression, context_text, context_parts, field_labels)

    # 2) 왜 자동으로 확정하지 않았나
    negative_hits = _matched_keywords(context_text, getattr(institution, "negative_keywords", None))
    positive_hits = _matched_keywords(context_text, getattr(institution, "keywords", None))

    for word in negative_hits:
        result.why_not_auto.append(
            f"{_where(word, context_parts, field_labels)}에 '{word}'이(가) 있습니다. 이 단어는 "
            f"'{candidate}'와 이름이 비슷한 일반 거래처(구매처·증권사 등)에서 주로 나오는 단어라 "
            "자동으로 확정하지 않았습니다."
        )

    if method in AI_METHODS and top1 is not None and top2 is not None and top2_name:
        if top1 - top2 < DEFAULT_MIN_SCORE_MARGIN:
            result.why_not_auto.append(
                f"2순위 후보 '{top2_name}'와 점수가 거의 같습니다 ({top1:.0%} 대 {top2:.0%}). "
                "어느 기관인지도 뚜렷하지 않습니다."
            )

    if context_text and not positive_hits and institution is not None:
        examples = [k.strip() for k in (institution.keywords or "").split(",") if k.strip()][:4]
        example_text = f" (예: {', '.join(examples)})" if examples else ""
        result.why_not_auto.append(
            f"적요·계정과목에 금융거래를 뜻하는 단어{example_text}가 없습니다."
        )
    elif positive_hits and not negative_hits:
        hits = ", ".join(f"'{w}'" for w in positive_hits)
        result.why_not_auto.append(
            f"금융거래 단어 {hits}은(는) 있지만, 이름이 충분히 비슷하지 않거나 후보가 뚜렷하지 않아 "
            "이것만으로는 확정하지 않았습니다."
        )

    if not context_text:
        result.why_not_auto.append("적요·계정과목 같은 문맥 정보 없이 이름만으로 판단해서 근거가 부족합니다.")

    # 3) 한 줄 참고 의견 (판단은 사람이 한다)
    if negative_hits:
        result.hint = "일반 거래처일 가능성이 있습니다. 분개 내용을 보고 판단해 주세요."
    elif method in AI_METHODS and not positive_hits:
        result.hint = "이름도 다르고 금융거래 흔적도 없어, 금융기관이 아닐 가능성이 높아 보입니다."

    return result


def _explain_mutual(
    expression: str, context_text: str, context_parts: list[str], field_labels: list[str] | None
) -> ReviewExplanation:
    """지역농협·신협·새마을금고처럼 이름 끝말로 찾은 조합에 대한 설명."""
    result = ReviewExplanation()
    mutual = match_mutual(expression)
    label = mutual.group.label if mutual else "지역 조합"
    result.why_candidate.append(
        f"'{expression}'은(는) 이름 끝이 {label} 형태라 지역 조합으로 보았습니다. 조합은 전국에 "
        "수천 곳이라 목록 대신 이름 끝말로 찾습니다."
    )

    positive, negative = mutual_keyword_hits(context_text)
    for word in negative:
        result.why_not_auto.append(
            f"{_where(word, context_parts, field_labels)}에 '{word}'이(가) 있어, 금융거래가 아니라 "
            "물건을 사고판 거래처일 수 있습니다."
        )
    if not context_text:
        result.why_not_auto.append("적요·계정과목 같은 문맥 정보가 없어 금융거래인지 알 수 없습니다.")
    elif not negative and not positive and mutual and mutual.group.ambiguous:
        result.why_not_auto.append(
            f"{label}은(는) 농산물·수산물·자재를 파는 구매처이기도 해서, 적요·계정과목에 대출·이자·예금 "
            "같은 금융거래 단어가 있을 때만 자동으로 확정합니다. 여기에는 그런 단어가 없습니다."
        )

    if negative:
        result.hint = "물건을 사고판 거래처일 가능성이 있습니다. 분개 내용을 보고 판단해 주세요."
    return result
