"""비즈니스 로직 계층(:class:`BudgetService`).

저장소(:mod:`budget_app.storage`)와 모델(:mod:`budget_app.models`) 사이에서
입력 검증, 예산 사용률 계산, 검색 필터, CSV 입출력, 백업, 반복 내역을 담당한다.
CLI(:mod:`budget_app.cli`)는 이 서비스만 호출하고 저장 파일 형식을 직접 다루지 않는다.

주요 설계
---------
* 모든 공개 메서드에 ``@measure_time`` / ``@log_execution`` 데코레이터를 적용해
  실행 시간과 호출 흐름을 공통 방식으로 기록한다.
* 읽기 작업(``list``/``search``/``summary``)은 저장소의 제너레이터를 끝까지 소비하며
  ``heapq.nlargest`` 등으로 한 번의 순회만으로 결과를 만든다.
* 검증 실패는 모두 :class:`ValidationError` 등 도메인 예외로 던지고, CLI 의
  ``@handle_errors`` 가 ``[오류]/[힌트]`` 메시지와 종료 코드로 변환한다.
"""
from __future__ import annotations

import calendar
import contextlib
import csv
import hashlib
import heapq
import io
import json
import logging
import os
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from .decorators import log_execution, measure_time
from .errors import (
    CategoryInUseError,
    NotFoundError,
    StorageError,
    ValidationError,
)
from .models import (
    CSV_HEADER,
    VALID_TYPES,
    Budget,
    Category,
    RecurringRule,
    Summary,
    Transaction,
    TransactionType,
)
from .storage import (
    BudgetStore,
    CategoryStore,
    RecurringStore,
    TransactionRepository,
    atomic_write_text,
)

logger = logging.getLogger("budget_app")

DATE_FORMAT = "%Y-%m-%d"
MONTH_FORMAT = "%Y-%m"
MAX_AMOUNT = 1_000_000_000_000  # 1조 원
MAX_MEMO_LENGTH = 200
MAX_TAG_LENGTH = 20
MAX_TAG_COUNT = 10
MAX_CATEGORY_LENGTH = 20

_TAG_SPLIT_RE = re.compile(r"[,;\s]+")
_CATEGORY_NAME_RE = re.compile(rf"^[0-9a-z가-힣_-]{{1,{MAX_CATEGORY_LENGTH}}}$")
_MONTH_RE = re.compile(r"^\d{4}-\d{1,2}$")

_TYPE_ALIASES: dict[str, TransactionType] = {
    "income": "income",
    "수입": "income",
    "expense": "expense",
    "지출": "expense",
}


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 결과 값 객체
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class ExportResult:
    """``export_csv`` 결과."""

    path: Path
    count: int


@dataclass(slots=True)
class ImportResult:
    """``import_csv`` 결과."""

    imported: int
    skipped: int
    errors: list[str] = field(default_factory=list)
    new_categories: list[str] = field(default_factory=list)


@dataclass(slots=True)
class RecurringApplyResult:
    """``apply_recurring`` 결과."""

    month: str
    created_ids: list[str] = field(default_factory=list)
    skipped: int = 0
    total_rules: int = 0

    @property
    def created_count(self) -> int:
        return len(self.created_ids)


@dataclass(slots=True)
class CategoryRemovalResult:
    """``remove_category`` 결과."""

    name: str
    replacement: str | None = None
    replaced_transactions: int = 0
    replaced_rules: int = 0


# ---------------------------------------------------------------------------
# 서비스
# ---------------------------------------------------------------------------
class BudgetService:
    """용돈기입장의 모든 유스케이스를 제공하는 서비스."""

    def __init__(self, data_dir: str | Path = "./data") -> None:
        self.data_dir = Path(data_dir)
        self.repo = TransactionRepository(self.data_dir)
        self.categories = CategoryStore(self.data_dir)
        self.budgets = BudgetStore(self.data_dir)
        self.recurring = RecurringStore(self.data_dir)
        # 초기 실행 시 기본 카테고리 자동 생성(안 A): categories.jsonl 이 없을 때만 생성
        self.categories.ensure_defaults()

    # ======================================================================
    # 입력 검증 유틸 (CLI 대화형 입력에서도 재사용)
    # ======================================================================
    @staticmethod
    def parse_date(value: str, field_name: str = "날짜") -> str:
        """``YYYY-MM-DD`` 날짜 검증 후 정규화된 문자열 반환."""
        text = (str(value) if value is not None else "").strip()
        try:
            parsed = datetime.strptime(text, DATE_FORMAT).date()
        except ValueError:
            raise ValidationError(
                f"{field_name} 형식이 올바르지 않습니다: {value!r}",
                hint="YYYY-MM-DD 형식으로 입력하세요. 예) 2026-12-19",
            ) from None
        return parsed.isoformat()

    @staticmethod
    def parse_month(value: str, field_name: str = "월") -> str:
        """``YYYY-MM`` 월 검증 후 정규화된 문자열 반환."""
        text = (str(value) if value is not None else "").strip()
        if not _MONTH_RE.fullmatch(text):
            raise ValidationError(
                f"{field_name} 형식이 올바르지 않습니다: {value!r}",
                hint="YYYY-MM 형식으로 입력하세요. 예) 2026-12",
            )
        try:
            parsed = datetime.strptime(text, MONTH_FORMAT).date()
        except ValueError:
            raise ValidationError(
                f"{field_name} 값이 올바르지 않습니다: {value!r}",
                hint="YYYY-MM 형식으로 입력하세요. 예) 2026-12",
            ) from None
        return f"{parsed.year:04d}-{parsed.month:02d}"

    @staticmethod
    def parse_amount(value: str | int, field_name: str = "금액") -> int:
        """1원 이상의 정수 금액 검증. ``12,000`` 처럼 쉼표가 있어도 허용한다."""
        if isinstance(value, bool):
            raise ValidationError("금액은 숫자여야 합니다.", hint="예) 12000 또는 12,000")
        if isinstance(value, int):
            amount = value
        else:
            text = str(value).strip().replace(",", "").replace("원", "").replace(" ", "")
            if not text:
                raise ValidationError(f"{field_name}을(를) 입력해야 합니다.", hint="예) 12000")
            if not re.fullmatch(r"[+-]?\d+", text):
                raise ValidationError(
                    f"{field_name}은(는) 숫자로 입력해야 합니다: {value!r}",
                    hint="예) 12000 또는 12,000 (소수점·문자 불가)",
                )
            amount = int(text)
        if amount <= 0:
            raise ValidationError(
                f"{field_name}은(는) 1원 이상의 양수여야 합니다: {amount}",
                hint="0 또는 음수는 입력할 수 없습니다.",
            )
        if amount > MAX_AMOUNT:
            raise ValidationError(
                f"{field_name}이(가) 너무 큽니다: {amount:,}",
                hint=f"{MAX_AMOUNT:,}원 이하로 입력하세요.",
            )
        return amount

    @staticmethod
    def normalize_type(value: str) -> TransactionType:
        """유형 검증: income/expense (수입/지출 별칭 허용)."""
        text = (str(value) if value is not None else "").strip().lower()
        if text not in _TYPE_ALIASES:
            raise ValidationError(
                f"유형은 income 또는 expense만 가능합니다: {value!r}",
                hint="income(수입) 또는 expense(지출) 중 하나를 입력하세요.",
            )
        return _TYPE_ALIASES[text]

    @staticmethod
    def normalize_tags(value: str | Iterable[str] | None) -> list[str]:
        """태그 문자열/목록을 정규화된 리스트로 변환(중복 제거, 앞의 # 제거)."""
        if value is None:
            return []
        parts: list[str]
        if isinstance(value, str):
            parts = _TAG_SPLIT_RE.split(value)
        else:
            parts = []
            for item in value:
                parts.extend(_TAG_SPLIT_RE.split(str(item)))
        tags: list[str] = []
        for part in parts:
            tag = part.strip().lstrip("#").strip()
            if not tag:
                continue
            if len(tag) > MAX_TAG_LENGTH:
                raise ValidationError(
                    f"태그는 {MAX_TAG_LENGTH}자 이하여야 합니다: {tag!r}",
                    hint="태그를 짧게 줄여 다시 입력하세요.",
                )
            if tag not in tags:
                tags.append(tag)
        if len(tags) > MAX_TAG_COUNT:
            raise ValidationError(
                f"태그는 최대 {MAX_TAG_COUNT}개까지 입력할 수 있습니다. (현재 {len(tags)}개)",
                hint="태그 개수를 줄이세요.",
            )
        return tags

    @staticmethod
    def normalize_category_name(value: str) -> str:
        """카테고리 이름을 소문자·공백 제거 후 형식 검증."""
        name = (str(value) if value is not None else "").strip().lower()
        if not name:
            raise ValidationError(
                "카테고리 이름을 입력해야 합니다.",
                hint="한글·영문·숫자·_·- 조합으로 1~20자. 예) food, cafe_latte, 식비",
            )
        if not _CATEGORY_NAME_RE.fullmatch(name):
            raise ValidationError(
                f"카테고리 이름이 올바르지 않습니다: {value!r}",
                hint="한글·영문 소문자·숫자·_·- 만 사용하며 20자 이하로 입력하세요. 예) food, cafe_latte",
            )
        return name

    @staticmethod
    def normalize_memo(value: str | None) -> str:
        """메모의 공백 정리 및 길이 검증."""
        if value is None:
            return ""
        text = re.sub(r"\s+", " ", str(value)).strip()
        if len(text) > MAX_MEMO_LENGTH:
            raise ValidationError(
                f"메모는 {MAX_MEMO_LENGTH}자 이하로 입력하세요. (현재 {len(text)}자)",
                hint="메모를 줄인 뒤 다시 시도하세요.",
            )
        return text

    @staticmethod
    def parse_day(value: str | int) -> int:
        """반복 내역의 '매월 며칠'(1~31) 검증."""
        if isinstance(value, bool):
            raise ValidationError("일(day)은 1~31 사이의 정수여야 합니다.", hint="예) -day 25")
        try:
            day = int(str(value).strip())
        except (TypeError, ValueError):
            raise ValidationError(
                f"일(day)은 1~31 사이의 정수여야 합니다: {value!r}",
                hint="예) -day 25",
            ) from None
        if not 1 <= day <= 31:
            raise ValidationError(
                f"일(day)은 1~31 사이여야 합니다: {day}",
                hint="말일보다 큰 날짜(예: 2월 31일)는 그 달의 말일로 자동 보정됩니다.",
            )
        return day

    @staticmethod
    def normalize_transaction_id(raw: str) -> str:
        """ID 표기 정규화: ``1`` 또는 ``tx-1`` → ``TX-000001``."""
        text = (str(raw) if raw is not None else "").strip().upper()
        if text.isdigit():
            return f"TX-{int(text):06d}"
        match = re.fullmatch(r"TX-(\d+)", text)
        if match:
            return f"TX-{int(match.group(1)):06d}"
        raise ValidationError(
            f"ID 형식이 올바르지 않습니다: {raw!r}",
            hint="예) TX-000001 (`list` 명령에서 ID를 확인할 수 있습니다)",
        )

    # ======================================================================
    # 내역 CRUD
    # ======================================================================
    @measure_time
    @log_execution
    def add_transaction(
        self,
        date_value: str,
        type_value: str,
        category: str,
        amount: str | int,
        memo: str = "",
        tags: str | Iterable[str] | None = None,
    ) -> Transaction:
        """새 내역을 검증 후 등록하고 저장한다."""
        tx = Transaction(
            id=self.repo.next_id(),
            date=self.parse_date(date_value),
            type=self.normalize_type(type_value),
            category=self.require_category(category),
            amount=self.parse_amount(amount),
            memo=self.normalize_memo(memo),
            tags=self.normalize_tags(tags),
            created_at=_now_iso(),
        )
        self.repo.add(tx)
        return tx

    @measure_time
    @log_execution
    def require_category(self, name: str) -> str:
        """카테고리 이름을 정규화하고 등록 여부까지 확인한다."""
        clean = self.normalize_category_name(name)
        if not self.categories.exists(clean):
            available = ", ".join(self.categories.list_names()) or "(없음)"
            raise ValidationError(
                f"등록되지 않은 카테고리입니다: {clean}",
                hint=f"등록된 카테고리: {available} / 새 카테고리는 `category add {clean}` 로 추가하세요.",
            )
        return clean

    @measure_time
    @log_execution
    def list_transactions(self, limit: int = 20) -> list[Transaction]:
        """최신순 내역을 스트리밍으로 상위 ``limit`` 건 반환한다.

        저장소 제너레이터를 ``heapq.nlargest`` 로 소비하므로 파일 전체를
        리스트로 만들지 않고도 상위 N건을 구할 수 있다.
        """
        if limit < 1:
            raise ValidationError(
                f"limit은 1 이상이어야 합니다: {limit}",
                hint="예) list -limit 10",
            )
        return heapq.nlargest(limit, self.repo.iter_all(), key=lambda tx: (tx.date, tx.id))

    @measure_time
    @log_execution
    def count_transactions(self) -> int:
        """전체 내역 건수(스트리밍)."""
        return self.repo.count()

    @measure_time
    @log_execution
    def search_transactions(
        self,
        *,
        from_date: str | None = None,
        to_date: str | None = None,
        category: str | None = None,
        type_: str | None = None,
        query: str | None = None,
        tag: str | None = None,
        limit: int | None = None,
    ) -> list[Transaction]:
        """필터 조합(기간·카테고리·유형·검색어·태그)으로 내역을 검색한다(최신순)."""
        from_norm = self.parse_date(from_date, "시작일") if from_date else None
        to_norm = self.parse_date(to_date, "종료일") if to_date else None
        if from_norm and to_norm and from_norm > to_norm:
            raise ValidationError(
                f"시작일({from_norm})이 종료일({to_norm})보다 늦습니다.",
                hint="-from 과 -to 순서를 바꿔 다시 입력하세요.",
            )
        type_norm = self.normalize_type(type_) if type_ else None
        category_norm = self.normalize_category_name(category) if category else None
        tag_norm = (str(tag).strip().lstrip("#").strip().lower()) if tag else ""
        query_norm = str(query).strip().lower() if query else ""
        if limit is not None and limit < 1:
            raise ValidationError(f"limit은 1 이상이어야 합니다: {limit}", hint="예) search -limit 10")

        def _matches(tx: Transaction) -> bool:
            if from_norm and tx.date < from_norm:
                return False
            if to_norm and tx.date > to_norm:
                return False
            if category_norm and tx.category != category_norm:
                return False
            if type_norm and tx.type != type_norm:
                return False
            if tag_norm and not any(t.lower() == tag_norm for t in tx.tags):
                return False
            if query_norm:
                haystack = " ".join([tx.id, tx.category, tx.memo, *tx.tags]).lower()
                if query_norm not in haystack:
                    return False
            return True

        filtered: Iterator[Transaction] = (tx for tx in self.repo.iter_all() if _matches(tx))
        if limit is not None:
            return heapq.nlargest(limit, filtered, key=lambda tx: (tx.date, tx.id))
        return sorted(filtered, key=lambda tx: (tx.date, tx.id), reverse=True)

    @measure_time
    @log_execution
    def update_transaction(
        self,
        tx_id: str,
        *,
        date_value: str | None = None,
        type_value: str | None = None,
        category: str | None = None,
        amount: str | int | None = None,
        memo: str | None = None,
        tags: str | Iterable[str] | None = None,
    ) -> Transaction:
        """옵션으로 지정된 필드만 수정하고 전체 파일을 원자적으로 교체한다."""
        if all(value is None for value in (date_value, type_value, category, amount, memo, tags)):
            raise ValidationError(
                "수정할 항목이 하나도 지정되지 않았습니다.",
                hint="예) update -id TX-000001 -amount 15000 -memo \"점심\"",
            )
        clean_id = self.normalize_transaction_id(tx_id)
        txs = self.repo.load_all()
        target = next((tx for tx in txs if tx.id == clean_id), None)
        if target is None:
            raise NotFoundError(
                f"해당 ID의 내역을 찾을 수 없습니다: {clean_id}",
                hint="`list` 명령으로 등록된 ID를 확인하세요.",
            )
        if date_value is not None:
            target.date = self.parse_date(date_value)
        if type_value is not None:
            target.type = self.normalize_type(type_value)
        if category is not None:
            target.category = self.require_category(category)
        if amount is not None:
            target.amount = self.parse_amount(amount)
        if memo is not None:
            target.memo = self.normalize_memo(memo)
        if tags is not None:
            target.tags = self.normalize_tags(tags)
        self.repo.save_all(txs)  # .tmp 쓰기 → os.replace 원자적 교체
        return target

    @measure_time
    @log_execution
    def delete_transaction(self, tx_id: str) -> Transaction:
        """ID 로 내역을 삭제하고 전체 파일을 원자적으로 교체한다."""
        clean_id = self.normalize_transaction_id(tx_id)
        return self.repo.delete(clean_id)

    # ======================================================================
    # 요약·예산
    # ======================================================================
    @measure_time
    @log_execution
    def summary(self, month: str | None = None, top: int = 3) -> Summary:
        """한 달의 총수입·총지출·잔액, 예산 사용률, 지출 TOP N 을 계산한다.

        저장소 제너레이터를 한 번만 순회하며 누적한다.
        """
        target_month = self.parse_month(month) if month else datetime.now().strftime("%Y-%m")
        if top < 0:
            raise ValidationError(f"top은 0 이상이어야 합니다: {top}", hint="예) summary -top 3")
        prefix = target_month + "-"
        total_income = 0
        total_expense = 0
        count = 0
        by_category: dict[str, list[int]] = {}  # category -> [합계, 건수]
        for tx in self.repo.iter_all():
            if not tx.date.startswith(prefix):
                continue
            count += 1
            if tx.type == "income":
                total_income += tx.amount
            else:
                total_expense += tx.amount
                bucket = by_category.setdefault(tx.category, [0, 0])
                bucket[0] += tx.amount
                bucket[1] += 1
        top_expenses: list[tuple[str, int, int]] = []
        if top > 0:
            ranked = sorted(
                ((category, values[0], values[1]) for category, values in by_category.items()),
                key=lambda item: (-item[1], item[0]),
            )
            top_expenses = ranked[:top]
        return Summary(
            month=target_month,
            transaction_count=count,
            total_income=total_income,
            total_expense=total_expense,
            balance=total_income - total_expense,
            budget=self.budgets.get(target_month),
            top_expenses=top_expenses,
        )

    @measure_time
    @log_execution
    def set_budget(self, month: str, amount: str | int) -> Budget:
        """월 예산을 설정(같은 달이 있으면 덮어쓰기)하고 영구 저장한다."""
        budget = Budget(
            month=self.parse_month(month),
            amount=self.parse_amount(amount, "예산"),
            updated_at=_now_iso(),
        )
        self.budgets.set(budget)
        return budget

    @measure_time
    @log_execution
    def get_budget(self, month: str) -> Budget | None:
        return self.budgets.get(self.parse_month(month))

    @measure_time
    @log_execution
    def list_budgets(self) -> list[Budget]:
        return self.budgets.list_all()

    # ======================================================================
    # 카테고리
    # ======================================================================
    @measure_time
    @log_execution
    def add_category(self, name: str) -> Category:
        clean = self.normalize_category_name(name)
        if self.categories.exists(clean):
            raise ValidationError(
                f"이미 등록된 카테고리입니다: {clean}",
                hint="`category list` 로 등록된 카테고리를 확인하세요.",
            )
        return self.categories.add(Category(name=clean, created_at=_now_iso()))

    @measure_time
    @log_execution
    def list_categories(self) -> list[Category]:
        return self.categories.load_all()

    @measure_time
    @log_execution
    def category_usage(self) -> dict[str, int]:
        """카테고리별 사용 건수(스트리밍 집계)."""
        usage: dict[str, int] = {}
        for tx in self.repo.iter_all():
            usage[tx.category] = usage.get(tx.category, 0) + 1
        return usage

    @measure_time
    @log_execution
    def remove_category(self, name: str, replace_with: str | None = None) -> CategoryRemovalResult:
        """카테고리 삭제.

        * 사용 중(내역 또는 반복 규칙)이고 ``replace_with`` 가 없으면 :class:`CategoryInUseError`.
        * ``replace_with`` 가 있으면 해당 카테고리를 모두 대체 카테고리로 옮긴 뒤 원자적으로 저장하고 삭제.
        """
        clean = self.normalize_category_name(name)
        if not self.categories.exists(clean):
            raise NotFoundError(
                f"카테고리를 찾을 수 없습니다: {clean}",
                hint="`category list` 로 등록된 카테고리를 확인하세요.",
            )
        txs = self.repo.load_all()
        txs_using = [tx for tx in txs if tx.category == clean]
        rules = self.recurring.load_all()
        rules_using = [rule for rule in rules if rule.category == clean]
        in_use = len(txs_using) + len(rules_using)

        result = CategoryRemovalResult(name=clean)
        if in_use:
            if not replace_with:
                sample = ", ".join(tx.id for tx in txs_using[:3])
                sample_text = f" (예: {sample}{' 외' if len(txs_using) > 3 else ''})" if sample else ""
                raise CategoryInUseError(
                    f"'{clean}' 카테고리는 내역 {len(txs_using)}건, 반복 규칙 {len(rules_using)}건에서 사용 중이라 삭제할 수 없습니다{sample_text}.",
                    hint=f"`category remove {clean} -replace <대체 카테고리>` 로 사용 중인 내역을 옮긴 뒤 삭제하세요.",
                )
            replacement = self.normalize_category_name(replace_with)
            if replacement == clean:
                raise ValidationError(
                    "대체 카테고리는 삭제 대상과 달라야 합니다.",
                    hint="다른 카테고리 이름을 -replace 로 지정하세요.",
                )
            if not self.categories.exists(replacement):
                available = ", ".join(c.name for c in self.categories.load_all() if c.name != clean) or "(없음)"
                raise ValidationError(
                    f"대체 카테고리가 등록되어 있지 않습니다: {replacement}",
                    hint=f"등록된 다른 카테고리: {available} / 먼저 `category add {replacement}` 로 추가하세요.",
                )
            if txs_using:
                for tx in txs:
                    if tx.category == clean:
                        tx.category = replacement
                self.repo.save_all(txs)  # 원자적 교체
            if rules_using:
                for rule in rules:
                    if rule.category == clean:
                        rule.category = replacement
                self.recurring.save_all(rules)  # 원자적 교체
            result.replacement = replacement
            result.replaced_transactions = len(txs_using)
            result.replaced_rules = len(rules_using)
        self.categories.remove(clean)
        return result

    # ======================================================================
    # CSV export / import
    # ======================================================================
    @measure_time
    @log_execution
    def export_csv(
        self,
        out_path: str | Path | None = None,
        *,
        month: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> ExportResult:
        """CSV 스키마(``date,type,category,amount,memo,tags``)로 내보내기.

        ``-month`` 또는 ``-from`` + ``-to`` 중 하나 이상 반드시 지정해야 한다.
        태그가 여러 개면 한 셀 안에서 ``;`` 로 구분한다.
        """
        month_norm = self.parse_month(month) if month else None
        from_norm = self.parse_date(from_date, "시작일") if from_date else None
        to_norm = self.parse_date(to_date, "종료일") if to_date else None
        if month_norm is None and not (from_norm and to_norm):
            raise ValidationError(
                "내보내기 범위를 지정해야 합니다. (-month 또는 -from 과 -to)",
                hint="예) export -month 2026-12 -out dec.csv  /  export -from 2026-12-01 -to 2026-12-31 -out dec.csv",
            )
        if month_norm is None and from_norm and not to_norm:
            raise ValidationError(
                "-from 을 지정하면 -to 도 함께 지정해야 합니다.",
                hint="예) export -from 2026-12-01 -to 2026-12-31 -out dec.csv",
            )
        if month_norm is None and to_norm and not from_norm:
            raise ValidationError(
                "-to 를 지정하면 -from 도 함께 지정해야 합니다.",
                hint="예) export -from 2026-12-01 -to 2026-12-31 -out dec.csv",
            )
        if from_norm and to_norm and from_norm > to_norm:
            raise ValidationError(
                f"시작일({from_norm})이 종료일({to_norm})보다 늦습니다.",
                hint="-from 과 -to 를 바꿔 다시 실행하세요.",
            )

        def _matches(tx: Transaction) -> bool:
            if month_norm and not tx.date.startswith(month_norm + "-"):
                return False
            if from_norm and tx.date < from_norm:
                return False
            if to_norm and tx.date > to_norm:
                return False
            return True

        rows = sorted(
            (tx for tx in self.repo.iter_all() if _matches(tx)),
            key=lambda tx: (tx.date, tx.id),
        )

        if out_path is None:
            label = month_norm or f"{from_norm}_{to_norm}"
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            target = Path.cwd() / f"budget_export_{label}_{stamp}.csv"
        else:
            target = Path(out_path)

        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(CSV_HEADER)
        for tx in rows:
            writer.writerow([tx.date, tx.type, tx.category, str(tx.amount), tx.memo, ";".join(tx.tags)])
        content = buffer.getvalue()
        atomic_write_text(target, lambda fp: fp.write(content))
        return ExportResult(path=target, count=len(rows))

    @measure_time
    @log_execution
    def import_csv(self, source: str | Path) -> ImportResult:
        """CSV(UTF-8, 헤더 ``date,type,category,amount,memo,tags``)를 가져온다.

        행 단위로 검증해 잘못된 행은 건너뛰고 오류 목록을 반환한다.
        CSV 에만 있는 새 카테고리는 자동 등록한다.
        """
        path = Path(source)
        if not path.exists():
            raise NotFoundError(
                f"가져올 파일을 찾을 수 없습니다: {path}",
                hint="파일 경로를 확인하세요. 예) import data.csv",
            )
        if path.is_dir():
            raise ValidationError(
                f"폴더는 가져올 수 없습니다: {path}",
                hint="CSV 파일 경로를 지정하세요.",
            )
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as fp:
                raw_rows = list(csv.reader(fp))
        except UnicodeDecodeError:
            raise ValidationError(
                f"CSV 파일이 UTF-8 인코딩이 아닙니다: {path.name}",
                hint="엑셀에서 'CSV UTF-8(쉼표로 분리)' 형식으로 다시 저장한 뒤 가져오세요.",
            ) from None
        except OSError as exc:
            raise StorageError(
                f"CSV 파일을 읽을 수 없습니다: {exc.strerror or exc}",
                hint="파일 권한과 경로를 확인하세요.",
            ) from exc

        if not raw_rows:
            raise ValidationError(
                "CSV 파일이 비어 있습니다.",
                hint=f"첫 줄에 헤더({','.join(CSV_HEADER)})가 있어야 합니다.",
            )
        header = [cell.strip().lower() for cell in raw_rows[0]]
        if tuple(header) != CSV_HEADER:
            raise ValidationError(
                f"CSV 헤더가 스키마와 다릅니다: {','.join(raw_rows[0])}",
                hint=f"헤더는 {','.join(CSV_HEADER)} 순서여야 합니다. (export 로 만든 파일을 참고하세요)",
            )

        existing_categories = set(self.categories.list_names())
        new_category_names: list[str] = []
        valid_txs: list[Transaction] = []
        errors: list[str] = []

        for line_no, row in enumerate(raw_rows[1:], start=2):
            if not any(cell.strip() for cell in row):
                continue  # 빈 줄 무시
            try:
                if len(row) < 4:
                    raise ValidationError(
                        f"열이 부족합니다({len(row)}개). 최소 date,type,category,amount 4개 열이 필요합니다."
                    )
                if len(row) > 6:
                    raise ValidationError(
                        f"열이 너무 많습니다({len(row)}개). 최대 6개 열(date,type,category,amount,memo,tags)까지 가능합니다."
                    )
                cells = [cell.strip() for cell in row] + [""] * (6 - len(row))
                date_value = self.parse_date(cells[0], "날짜")
                type_value = self.normalize_type(cells[1])
                category_value = self.normalize_category_name(cells[2])
                amount_value = self.parse_amount(cells[3])
                memo_value = self.normalize_memo(cells[4])
                tags_value = self.normalize_tags(cells[5])
                if category_value not in existing_categories and category_value not in new_category_names:
                    new_category_names.append(category_value)
                valid_txs.append(
                    Transaction(
                        id=self.repo.next_id(),
                        date=date_value,
                        type=type_value,
                        category=category_value,
                        amount=amount_value,
                        memo=memo_value,
                        tags=tags_value,
                        created_at=_now_iso(),
                    )
                )
            except ValidationError as exc:
                errors.append(f"{line_no}행: {exc.message}")

        if not valid_txs:
            if errors:
                raise ValidationError(
                    f"가져올 수 있는 유효한 행이 없습니다. (건너뜀 {len(errors)}건) 첫 오류 — {errors[0]}",
                    hint=f"CSV 형식이 {','.join(CSV_HEADER)} 순서인지 확인하세요.",
                )
            raise ValidationError(
                "CSV 파일에 가져올 데이터 행이 없습니다. (헤더만 있음)",
                hint="헤더 아래에 내역 줄을 추가한 뒤 다시 실행하세요.",
            )

        now = _now_iso()
        if new_category_names:
            self.categories.add_many([Category(name=name, created_at=now) for name in new_category_names])
        self.repo.add_many(valid_txs)
        return ImportResult(
            imported=len(valid_txs),
            skipped=len(errors),
            errors=errors,
            new_categories=new_category_names,
        )

    # ======================================================================
    # 백업
    # ======================================================================
    @measure_time
    @log_execution
    def backup(self, out_dir: str | Path | None = None) -> Path:
        """모든 저장 파일을 타임스탬프 ZIP 파일로 백업한다.

        기본 위치는 ``<data_dir>/backups/`` 이며, ``.tmp`` 에 만든 뒤
        ``os.replace`` 로 완성된 파일 이름을 부여한다. ZIP 안에는 각 JSONL 의
        크기와 SHA-256 을 담은 ``manifest.json`` 도 함께 들어간다.
        """
        target_dir = Path(out_dir) if out_dir else self.data_dir / "backups"
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(
                f"백업 폴더를 만들 수 없습니다: {target_dir} ({exc.strerror or exc})",
                hint="백업 폴더 경로와 쓰기 권한을 확인하세요.",
            ) from exc

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        archive = target_dir / f"budget_backup_{stamp}.zip"
        suffix = 2
        while archive.exists():
            archive = target_dir / f"budget_backup_{stamp}_{suffix}.zip"
            suffix += 1

        candidates = [
            self.repo.path,
            self.categories.path,
            self.budgets.path,
            self.recurring.path,
            self.repo.meta.path,
        ]
        files = [path for path in candidates if path.exists()]
        tmp_zip = archive.with_name(archive.name + ".tmp")
        try:
            manifest: dict[str, Any] = {
                "format": "budget_app-backup-v1",
                "created_at": _now_iso(),
                "files": [],
            }
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for path in files:
                    data = path.read_bytes()
                    zf.writestr(path.name, data)
                    manifest["files"].append(
                        {
                            "name": path.name,
                            "bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                        }
                    )
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            os.replace(tmp_zip, archive)
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp_zip.unlink()
            raise StorageError(
                f"백업 파일을 만들 수 없습니다: {exc.strerror or exc}",
                hint="디스크 공간과 폴더 권한을 확인하세요.",
            ) from exc
        except Exception:
            with contextlib.suppress(OSError):
                tmp_zip.unlink()
            raise
        return archive

    # ======================================================================
    # 반복 내역 (보너스)
    # ======================================================================
    @measure_time
    @log_execution
    def add_recurring(
        self,
        *,
        type_value: str,
        category: str,
        amount: str | int,
        day: str | int = 1,
        memo: str = "",
        tags: str | Iterable[str] | None = None,
    ) -> RecurringRule:
        """매월 반복될 내역 규칙을 등록한다."""
        rule = RecurringRule(
            id=self.recurring.next_id(),
            type=self.normalize_type(type_value),
            category=self.require_category(category),
            amount=self.parse_amount(amount),
            day=self.parse_day(day),
            memo=self.normalize_memo(memo),
            tags=self.normalize_tags(tags),
            created_at=_now_iso(),
        )
        self.recurring.add(rule)
        return rule

    @measure_time
    @log_execution
    def list_recurring(self) -> list[RecurringRule]:
        return self.recurring.load_all()

    @measure_time
    @log_execution
    def apply_recurring(self, month: str) -> RecurringApplyResult:
        """반복 규칙으로 특정 월의 내역을 생성한다.

        이미 그 달에 적용된 규칙(``applied_months``)과 비활성 규칙은 건너뛴다.
        지정한 일(day)이 그 달의 말일보다 크면 말일로 보정한다(예: 2월 31일 → 2월 28일).
        """
        month_norm = self.parse_month(month)
        year, mon = (int(part) for part in month_norm.split("-"))
        last_day = calendar.monthrange(year, mon)[1]
        rules = self.recurring.load_all()
        result = RecurringApplyResult(month=month_norm, total_rules=len(rules))
        new_txs: list[Transaction] = []
        for rule in rules:
            if not rule.active or month_norm in rule.applied_months:
                result.skipped += 1
                continue
            day = min(rule.day, last_day)
            tx = Transaction(
                id=self.repo.next_id(),
                date=f"{month_norm}-{day:02d}",
                type=rule.type,
                category=rule.category,
                amount=rule.amount,
                memo=rule.memo,
                tags=list(rule.tags),
                created_at=_now_iso(),
            )
            new_txs.append(tx)
            rule.applied_months.append(month_norm)
            result.created_ids.append(tx.id)
        if new_txs:
            self.repo.add_many(new_txs)
            self.recurring.save_all(rules)
        return result
