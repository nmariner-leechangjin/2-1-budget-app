"""도메인 모델(dataclass) 정의.

모든 영구 저장 레코드는 이 모델을 거쳐 JSONL(dict)과 상호 변환된다.
``from __future__ import annotations`` 와 타입 힌트로 필드 계약을 명확히 하여
저장소·서비스·포맷터 계층이 같은 자료 구조를 공유하도록 한다.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

TransactionType = Literal["income", "expense"]

VALID_TYPES: tuple[str, ...] = ("income", "expense")
TYPE_LABELS: dict[str, str] = {"income": "수입", "expense": "지출"}

# 초기 실행 시 자동 생성되는 기본 카테고리 (README '기본 카테고리 자동 생성 - 안 A')
DEFAULT_CATEGORIES: tuple[str, ...] = ("food", "transport", "rent", "salary", "etc")

# import/export CSV 의 고정 스키마 (헤더 순서까지 고정)
CSV_HEADER: tuple[str, ...] = ("date", "type", "category", "amount", "memo", "tags")


@dataclass(slots=True)
class Transaction:
    """가계부 내역 한 건. ``transactions.jsonl`` 의 한 줄과 1:1 대응한다."""

    id: str                      # "TX-000001" 형식
    date: str                    # "YYYY-MM-DD"
    type: TransactionType        # "income" | "expense"
    category: str                # 등록된 카테고리 이름
    amount: int                  # 1원 이상의 정수
    memo: str = ""
    tags: list[str] = field(default_factory=list)
    created_at: str = ""         # ISO-8601 등록 시각

    def to_dict(self) -> dict[str, Any]:
        """JSON 직렬화 가능한 dict 로 변환."""
        return {
            "id": self.id,
            "date": self.date,
            "type": self.type,
            "category": self.category,
            "amount": self.amount,
            "memo": self.memo,
            "tags": list(self.tags),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Transaction":
        """저장된 dict 에서 복원. 형식이 깨진 레코드는 ValueError 를 던진다."""
        tx_type = data["type"]
        if tx_type not in VALID_TYPES:
            raise ValueError(f"invalid transaction type: {tx_type!r}")
        amount = data["amount"]
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ValueError(f"invalid amount: {amount!r}")
        tags_raw = data.get("tags", [])
        if not isinstance(tags_raw, list):
            raise ValueError("tags must be a list")
        return cls(
            id=str(data["id"]),
            date=str(data["date"]),
            type=tx_type,
            category=str(data["category"]),
            amount=amount,
            memo=str(data.get("memo", "")),
            tags=[str(tag) for tag in tags_raw],
            created_at=str(data.get("created_at", "")),
        )

    @property
    def type_label(self) -> str:
        """화면 표시용 유형 이름(수입/지출)."""
        return TYPE_LABELS.get(self.type, self.type)

    @property
    def sort_key(self) -> tuple[str, str]:
        """최신순 정렬 키: 날짜 내림차순, 같은 날짜면 ID 내림차순."""
        return (self.date, self.id)


@dataclass(slots=True)
class Category:
    """카테고리 한 건. ``categories.jsonl`` 의 한 줄과 1:1 대응한다."""

    name: str
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "created_at": self.created_at}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Category":
        name = str(data["name"]).strip()
        if not name:
            raise ValueError("empty category name")
        return cls(name=name, created_at=str(data.get("created_at", "")))


@dataclass(slots=True)
class Budget:
    """월 예산 한 건. ``budgets.jsonl`` 의 한 줄과 1:1 대응한다. (월당 1건)"""

    month: str                   # "YYYY-MM"
    amount: int
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"month": self.month, "amount": self.amount, "updated_at": self.updated_at}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Budget":
        month = str(data["month"])
        amount = data["amount"]
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ValueError(f"invalid budget amount: {amount!r}")
        return cls(month=month, amount=amount, updated_at=str(data.get("updated_at", "")))


@dataclass(slots=True)
class RecurringRule:
    """매월 반복되는 내역 규칙. ``recurring.jsonl`` 의 한 줄과 1:1 대응한다."""

    id: str                      # "RC-000001" 형식
    type: TransactionType
    category: str
    amount: int
    day: int = 1                 # 매월 몇 일에 생성할지 (1~31, 말일보다 크면 말일로 보정)
    memo: str = ""
    tags: list[str] = field(default_factory=list)
    active: bool = True
    applied_months: list[str] = field(default_factory=list)  # 이미 생성한 "YYYY-MM" 목록(중복 생성 방지)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "category": self.category,
            "amount": self.amount,
            "day": self.day,
            "memo": self.memo,
            "tags": list(self.tags),
            "active": self.active,
            "applied_months": list(self.applied_months),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RecurringRule":
        tx_type = data["type"]
        if tx_type not in VALID_TYPES:
            raise ValueError(f"invalid recurring type: {tx_type!r}")
        amount = data["amount"]
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise ValueError(f"invalid recurring amount: {amount!r}")
        return cls(
            id=str(data["id"]),
            type=tx_type,
            category=str(data["category"]),
            amount=amount,
            day=int(data.get("day", 1)),
            memo=str(data.get("memo", "")),
            tags=[str(tag) for tag in data.get("tags", [])],
            active=bool(data.get("active", True)),
            applied_months=[str(m) for m in data.get("applied_months", [])],
            created_at=str(data.get("created_at", "")),
        )


@dataclass(slots=True)
class Summary:
    """``summary`` 명령 계산 결과(값 객체)."""

    month: str
    transaction_count: int
    total_income: int
    total_expense: int
    balance: int
    budget: Budget | None = None
    top_expenses: list[tuple[str, int, int]] = field(default_factory=list)  # (카테고리, 금액, 건수)

    @property
    def has_data(self) -> bool:
        """해당 월에 내역이 한 건이라도 있는지."""
        return self.transaction_count > 0

    @property
    def usage_percent(self) -> float | None:
        """예산 사용률(%). 예산이 없으면 None."""
        if self.budget is None or self.budget.amount <= 0:
            return None
        return self.total_expense / self.budget.amount * 100.0

    @property
    def is_over_budget(self) -> bool:
        """지출이 예산을 초과했는지."""
        return self.budget is not None and self.total_expense > self.budget.amount

    @property
    def over_amount(self) -> int:
        """예산 초과 금액(초과하지 않으면 0)."""
        if self.budget is None:
            return 0
        return max(0, self.total_expense - self.budget.amount)

    @property
    def remaining_budget(self) -> int | None:
        """남은 예산. 예산이 없으면 None."""
        if self.budget is None:
            return None
        return self.budget.amount - self.total_expense
