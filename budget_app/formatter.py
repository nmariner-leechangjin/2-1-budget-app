"""콘솔 출력 포맷터(외부 라이브러리 없이 문자열 폭 정렬 테이블).

한글·이모지 등 전각(East Asian Wide) 문자는 터미널에서 2칸을 차지하므로
``len()`` 대신 :func:`display_width` 로 실제 표시 폭을 계산해 셀을 맞춘다.
"""
from __future__ import annotations

import unicodedata
from typing import Sequence

from .models import TYPE_LABELS, Budget, Category, RecurringRule, Summary, Transaction

__all__ = [
    "display_width",
    "truncate",
    "pad",
    "render_table",
    "format_won",
    "render_bar",
    "format_transaction_line",
    "render_transactions",
    "render_summary",
    "render_budgets",
    "render_categories",
    "render_recurring",
]


# ---------------------------------------------------------------------------
# 문자열 폭 계산
# ---------------------------------------------------------------------------
def _char_width(char: str) -> int:
    """문자 하나의 터미널 표시 폭(결합 문자 0, 전각 2, 그 외 1)."""
    if unicodedata.combining(char):
        return 0
    if unicodedata.east_asian_width(char) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    """문자열의 터미널 표시 폭 합계."""
    return sum(_char_width(char) for char in text)


def truncate(text: str, max_width: int) -> str:
    """표시 폭이 ``max_width`` 를 넘으면 ``…`` 를 붙여 자른다."""
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    ellipsis = "…"
    limit = max_width - display_width(ellipsis)
    if limit <= 0:
        return ellipsis
    result: list[str] = []
    used = 0
    for char in text:
        width = _char_width(char)
        if used + width > limit:
            break
        result.append(char)
        used += width
    return "".join(result) + ellipsis


def pad(text: str, width: int, align: str = "left") -> str:
    """표시 폭 기준으로 공백을 채워 ``width`` 폭으로 만든다."""
    text = str(text)
    gap = width - display_width(text)
    if gap <= 0:
        return text
    if align == "right":
        return " " * gap + text
    if align == "center":
        left = gap // 2
        return " " * left + text + " " * (gap - left)
    return text + " " * gap


# ---------------------------------------------------------------------------
# 테이블
# ---------------------------------------------------------------------------
def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    aligns: Sequence[str] | None = None,
) -> str:
    """박스 문자 테이블을 문자열로 렌더링한다.

    각 열의 폭은 헤더와 모든 셀의 표시 폭 최댓값으로 정해지며,
    ``aligns`` 로 열별 정렬(``left``/``right``/``center``)을 지정할 수 있다.
    """
    header_cells = [str(h) for h in headers]
    body_rows = [[str(cell) for cell in row] for row in rows]
    column_count = len(header_cells)
    column_aligns = list(aligns) if aligns else ["left"] * column_count
    widths = [display_width(cell) for cell in header_cells]
    for row in body_rows:
        for index in range(column_count):
            cell = row[index] if index < len(row) else ""
            widths[index] = max(widths[index], display_width(cell))

    def _border(left: str, middle: str, right: str) -> str:
        return left + middle.join("─" * (width + 2) for width in widths) + right

    def _row(cells: Sequence[str]) -> str:
        padded = [
            pad(cells[index] if index < len(cells) else "", widths[index], column_aligns[index])
            for index in range(column_count)
        ]
        return "│ " + " │ ".join(padded) + " │"

    lines = [
        _border("┌", "┬", "┐"),
        _row(header_cells),
        _border("├", "┼", "┤"),
    ]
    lines.extend(_row(row) for row in body_rows)
    lines.append(_border("└", "┴", "┘"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 금액·게이지
# ---------------------------------------------------------------------------
def format_won(amount: int) -> str:
    """천 단위 쉼표를 넣은 원화 표기."""
    return f"{amount:,}원"


def render_bar(percent: float, width: int = 10) -> str:
    """예산 사용률 막대 그래프(최대 width 칸)."""
    if percent <= 0:
        filled = 0
    else:
        filled = min(width, int(percent / 100.0 * width))
    return "[" + "█" * filled + "░" * (width - filled) + "]"


# ---------------------------------------------------------------------------
# 내역
# ---------------------------------------------------------------------------
_TX_HEADERS = ("ID", "날짜", "유형", "카테고리", "금액", "메모", "태그")
_TX_ALIGNS = ("left", "left", "center", "left", "right", "left", "left")


def _tx_cells(tx: Transaction) -> list[str]:
    return [
        tx.id,
        tx.date,
        TYPE_LABELS.get(tx.type, tx.type),
        tx.category,
        format_won(tx.amount),
        tx.memo or "-",
        " ".join(f"#{tag}" for tag in tx.tags) if tx.tags else "-",
    ]


def format_transaction_line(tx: Transaction) -> str:
    """내역 한 건을 한 줄 문자열로 표현(등록/수정/삭제 결과 안내용)."""
    memo = tx.memo or "-"
    tags = " ".join(f"#{tag}" for tag in tx.tags) if tx.tags else "-"
    return f"{tx.id} | {tx.date} | {TYPE_LABELS.get(tx.type, tx.type)} | {tx.category} | {format_won(tx.amount)} | {memo} | {tags}"


def render_transactions(transactions: Sequence[Transaction]) -> str:
    """내역 목록을 정렬된 테이블로 렌더링한다."""
    if not transactions:
        return "(표시할 내역이 없습니다)"
    rows = [_tx_cells(tx) for tx in transactions]
    return render_table(_TX_HEADERS, rows, _TX_ALIGNS)


# ---------------------------------------------------------------------------
# 요약
# ---------------------------------------------------------------------------
def render_summary(summary: Summary) -> str:
    """``summary`` 명령 출력(총수입·총지출·잔액·예산 사용률·지출 TOP N)."""
    title = f"{summary.month} 요약"
    if not summary.has_data:
        lines = [f"[{title}] 데이터 없음"]
        if summary.budget is not None:
            lines.append(f"  {pad('예산', 6)} : {format_won(summary.budget.amount)} (사용 내역 없음)")
        return "\n".join(lines)

    lines = [f"══ {title} (총 {summary.transaction_count}건) ══"]
    lines.append(f"  {pad('총수입', 8)}: {format_won(summary.total_income)}")
    lines.append(f"  {pad('총지출', 8)}: {format_won(summary.total_expense)}")
    lines.append(f"  {pad('잔액', 8)}: {format_won(summary.balance)}")

    percent = summary.usage_percent
    if summary.budget is not None and percent is not None:
        lines.append(f"  {pad('예산', 8)}: {format_won(summary.budget.amount)}")
        lines.append(f"  {pad('사용률', 8)}: {percent:6.1f}% {render_bar(percent)}")
        if summary.is_over_budget:
            lines.append(
                f"  [경고] 예산 초과! {format_won(summary.over_amount)} 초과했습니다. "
                f"(예산 {format_won(summary.budget.amount)} / 지출 {format_won(summary.total_expense)})"
            )
        else:
            lines.append(f"  {pad('남은 예산', 8)}: {format_won(summary.remaining_budget or 0)}")
    else:
        lines.append(f"  {pad('예산', 8)}: 미설정 (budget set -month {summary.month} -amount 500000)")

    if summary.top_expenses:
        lines.append(f"  지출 TOP {len(summary.top_expenses)}")
        for rank, (category, amount, count) in enumerate(summary.top_expenses, start=1):
            share = (amount / summary.total_expense * 100.0) if summary.total_expense else 0.0
            lines.append(
                f"    {rank}. {pad(category, 14)} {pad(format_won(amount), 14, 'right')} ({count}건, {share:.1f}%)"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 예산·카테고리·반복 내역 테이블
# ---------------------------------------------------------------------------
def render_budgets(budgets: Sequence[Budget]) -> str:
    if not budgets:
        return "(설정된 예산이 없습니다)"
    rows = [[budget.month, format_won(budget.amount), budget.updated_at or "-"] for budget in budgets]
    return render_table(("월", "예산", "수정 시각"), rows, ("left", "right", "left"))


def render_categories(categories: Sequence[Category], usage: dict[str, int] | None = None) -> str:
    if not categories:
        return "(등록된 카테고리가 없습니다)"
    usage = usage or {}
    rows = [
        [str(index), category.name, f"{usage.get(category.name, 0)}건", category.created_at or "-"]
        for index, category in enumerate(categories, start=1)
    ]
    return render_table(("번호", "카테고리", "사용", "등록 시각"), rows, ("right", "left", "right", "left"))


def render_recurring(rules: Sequence[RecurringRule]) -> str:
    if not rules:
        return "(등록된 반복 내역이 없습니다)"
    rows = []
    for rule in rules:
        rows.append(
            [
                rule.id,
                f"매월 {rule.day}일",
                TYPE_LABELS.get(rule.type, rule.type),
                rule.category,
                format_won(rule.amount),
                rule.memo or "-",
                " ".join(f"#{tag}" for tag in rule.tags) if rule.tags else "-",
                "활성" if rule.active else "중지",
                ", ".join(rule.applied_months) if rule.applied_months else "-",
            ]
        )
    headers = ("ID", "주기", "유형", "카테고리", "금액", "메모", "태그", "상태", "적용된 월")
    aligns = ("left", "center", "center", "left", "right", "left", "left", "center", "left")
    return render_table(headers, rows, aligns)
