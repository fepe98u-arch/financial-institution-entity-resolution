"""institution_master / institution_alias에 대한 기본 CRUD 함수.

모든 조회는 SQLAlchemy ORM을 통해 이루어지며, 문자열을 이어붙여 SQL을
직접 만들지 않는다 (SQL Injection 방지). 원본 300,000건 분개 저장용이 아니라
마스터 데이터와 실행 상태 관리용 DB이다.
"""

from pathlib import Path

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from src.database.models import Base, InstitutionAlias, InstitutionMaster


def init_db(engine) -> None:
    """정의된 모든 테이블을 생성한다 (이미 있으면 건너뜀)."""
    Base.metadata.create_all(engine)


# ---------------------------------------------------------------------------
# institution_master
# ---------------------------------------------------------------------------


def add_institution(
    session: Session,
    canonical_name: str,
    institution_type: str,
    english_name: str | None = None,
    keywords: str | None = None,
    negative_keywords: str | None = None,
) -> InstitutionMaster:
    institution = InstitutionMaster(
        canonical_name=canonical_name,
        institution_type=institution_type,
        english_name=english_name,
        keywords=keywords,
        negative_keywords=negative_keywords,
        active=True,
    )
    session.add(institution)
    session.commit()
    session.refresh(institution)
    return institution


def list_institutions(session: Session, active_only: bool = False) -> list[InstitutionMaster]:
    stmt = select(InstitutionMaster).order_by(InstitutionMaster.canonical_name)
    if active_only:
        stmt = stmt.where(InstitutionMaster.active.is_(True))
    return list(session.scalars(stmt))


def list_institutions_with_aliases(session: Session, active_only: bool = False) -> list[InstitutionMaster]:
    """별칭(aliases)을 미리 로딩해서 반환한다. session을 닫은 뒤에도 alias 목록에 접근할 수 있다.

    금융기관 정규화 매칭(Phase 3)에서 사용한다.
    """
    stmt = select(InstitutionMaster).options(selectinload(InstitutionMaster.aliases)).order_by(
        InstitutionMaster.canonical_name
    )
    if active_only:
        stmt = stmt.where(InstitutionMaster.active.is_(True))
    return list(session.scalars(stmt))


def set_institution_active(session: Session, institution_id: int, active: bool) -> None:
    institution = session.get(InstitutionMaster, institution_id)
    if institution is None:
        raise ValueError(f"institution_id={institution_id} 를 찾을 수 없습니다.")
    institution.active = active
    session.commit()


# ---------------------------------------------------------------------------
# institution_alias
# ---------------------------------------------------------------------------


def add_alias(
    session: Session,
    institution_id: int,
    alias_text: str,
    alias_type: str | None = None,
) -> InstitutionAlias:
    alias = InstitutionAlias(
        institution_id=institution_id,
        alias_text=alias_text,
        normalized_alias=alias_text.strip().upper(),
        alias_type=alias_type,
        active=True,
    )
    session.add(alias)
    session.commit()
    session.refresh(alias)
    return alias


def list_aliases(session: Session, institution_id: int | None = None) -> list[InstitutionAlias]:
    stmt = select(InstitutionAlias).order_by(InstitutionAlias.alias_text)
    if institution_id is not None:
        stmt = stmt.where(InstitutionAlias.institution_id == institution_id)
    return list(session.scalars(stmt))


def set_alias_active(session: Session, alias_id: int, active: bool) -> None:
    alias = session.get(InstitutionAlias, alias_id)
    if alias is None:
        raise ValueError(f"alias_id={alias_id} 를 찾을 수 없습니다.")
    alias.active = active
    session.commit()


# ---------------------------------------------------------------------------
# 상태 조회 (Database 상태 화면에서 사용)
# ---------------------------------------------------------------------------


def get_db_counts(session: Session) -> dict:
    """비밀번호 등 민감정보 없이, 화면에 보여줄 개수만 반환한다."""
    return {
        "institution_count": session.scalar(select(func.count()).select_from(InstitutionMaster)) or 0,
        "alias_count": session.scalar(select(func.count()).select_from(InstitutionAlias)) or 0,
    }


# ---------------------------------------------------------------------------
# 기본 금융기관 목록 (data/master/financial_institutions.yaml)
# ---------------------------------------------------------------------------

DEFAULT_MASTER_PATH = Path(__file__).resolve().parents[2] / "data" / "master" / "financial_institutions.yaml"


def load_default_master(path: Path = DEFAULT_MASTER_PATH) -> dict:
    """기본 금융기관 목록 파일을 읽는다. 종류별 기본 키워드를 각 기관에 채워 넣는다."""
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    defaults = data.get("defaults", {})
    institutions = []
    for item in data["institutions"]:
        type_defaults = defaults.get(item["type"], {})
        institutions.append(
            {
                "canonical_name": item["name"],
                "institution_type": item["type"],
                "english_name": item.get("english"),
                "keywords": item.get("keywords", type_defaults.get("keywords")),
                "negative_keywords": item.get("negative_keywords", type_defaults.get("negative_keywords")),
                "aliases": item.get("aliases") or [],
            }
        )
    return {"institutions": institutions, "retired_aliases": data.get("retired_aliases") or []}


def seed_sample_master_data(session: Session, path: Path = DEFAULT_MASTER_PATH) -> int:
    """기본 금융기관 목록에서 아직 없는 기관·별칭만 추가한다 (여러 번 실행해도 안전).

    이미 등록된 기관의 이름/키워드는 덮어쓰지 않는다 — 관리자가 화면에서 고친 값을
    지키기 위함이다. retired_aliases에 적힌 별칭은 비활성화한다.

    Returns: 새로 추가된 기관 수.
    """
    master = load_default_master(path)
    existing = {i.canonical_name: i for i in list_institutions_with_aliases(session)}

    added = 0
    for item in master["institutions"]:
        institution = existing.get(item["canonical_name"])
        if institution is None:
            institution = InstitutionMaster(
                canonical_name=item["canonical_name"],
                institution_type=item["institution_type"],
                english_name=item["english_name"],
                keywords=item["keywords"],
                negative_keywords=item["negative_keywords"],
                active=True,
            )
            session.add(institution)
            added += 1
        known_aliases = {a.alias_text for a in institution.aliases}
        for alias_text in item["aliases"]:
            if alias_text not in known_aliases:
                institution.aliases.append(
                    InstitutionAlias(
                        alias_text=alias_text,
                        normalized_alias=alias_text.strip().upper(),
                        alias_type="ALIAS",
                        active=True,
                    )
                )

    retired = set(master["retired_aliases"])
    if retired:
        for alias in session.scalars(select(InstitutionAlias).where(InstitutionAlias.alias_text.in_(retired))):
            alias.active = False

    session.commit()
    return added
