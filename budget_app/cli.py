"""CLI 계층 — ``python -m budget_app <command> [options]`` 진입점.

* 모든 옵션은 단일 대시(``-limit``)와 이중 대시(``--limit``)를 모두 허용한다.
  (``argparse.allow_abbrev = False`` 로 접두사 오해를 막는다.)
* ``argparse`` 의 사용법 오류는 :class:`UsageError` 로 바꿔 다른 오류와 동일하게
  ``[오류] 원인`` + ``[힌트] 해결 방법`` 형식으로 출력한다.
* 각 명령 핸들러는 ``@handle_errors`` 로 감싸여 어떤 경우에도 Traceback 을 출력하지 않는다.
  성공 시 종료 코드 ``0``, 오류 시 ``0 이 아닌 값`` (사용법 오류 2, 일반 오류 1, 취소 130).
* 일반 출력은 stdout, 오류 메시지(``[오류]``/``[힌트]``)는 stderr 로 보낸다.
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable, NoReturn, Sequence

from . import formatter
from .decorators import handle_errors, log_execution
from .errors import BudgetAppError, NotFoundError, OperationCancelled, UsageError, ValidationError
from .models import TYPE_LABELS
from .service import BudgetService

logger = logging.getLogger("budget_app")

PROG = "budget_app"


# ---------------------------------------------------------------------------
# argparse 커스터마이징
# ---------------------------------------------------------------------------
class BudgetArgumentParser(argparse.ArgumentParser):
    """``error()`` 를 :class:`UsageError` 로 바꿔 통일된 오류 형식을 쓰는 파서."""

    def error(self, message: str) -> NoReturn:  # type: ignore[override]
        raise UsageError(message)


def _add_help_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-h", "-help", "--help",
        action="help",
        help="이 도움말을 출력하고 종료합니다.",
    )


def _add_data_dir_option(parser: argparse.ArgumentParser, *, suppress_default: bool = True) -> None:
    parser.add_argument(
        "-data-dir", "--data-dir",
        dest="data_dir",
        default=argparse.SUPPRESS if suppress_default else "./data",
        metavar="DIR",
        help="데이터 저장 폴더 (기본: ./data)",
    )


def _make_parser(subparsers: Any, name: str, help_text: str, description: str | None = None) -> BudgetArgumentParser:
    parser: BudgetArgumentParser = subparsers.add_parser(
        name,
        help=help_text,
        description=description or help_text,
        add_help=False,
        allow_abbrev=False,
    )
    _add_help_option(parser)
    _add_data_dir_option(parser)
    return parser


# ---------------------------------------------------------------------------
# 대화형 입력 도우미
# ---------------------------------------------------------------------------
def _prompt(
    label: str,
    *,
    validator: Callable[[str], Any] | None = None,
    default: str | None = None,
    allow_empty: bool = False,
) -> Any:
    """한 줄을 입력받아 검증한다. 잘못된 값이면 ``[오류]`` 를 보여주고 다시 묻는다."""
    default_text = f" [Enter={default}]" if default not in (None, "") else ""
    while True:
        try:
            raw = input(f"{label}{default_text}: ")
        except EOFError:
            raise OperationCancelled(
                "입력이 끝나 등록을 취소했습니다.",
                hint="add 는 날짜·유형·카테고리·금액·메모·태그 순서로 한 줄에 하나씩 입력받습니다.",
            ) from None
        value = raw.strip()
        if value == "" and default is not None:
            value = str(default)
        if value == "" and not allow_empty:
            print("[오류] 필수 입력 항목입니다. 다시 입력하세요.")
            continue
        if validator is not None:
            try:
                return validator(value)
            except BudgetAppError as exc:
                print(f"[오류] {exc.message}")
                if exc.hint:
                    print(f"[힌트] {exc.hint}")
                continue
        return value


# ---------------------------------------------------------------------------
# 명령 핸들러
# ---------------------------------------------------------------------------
@handle_errors
@log_execution
def cmd_add(args: argparse.Namespace) -> int:
    """add: 대화형 입력으로 새 내역을 등록한다."""
    service = BudgetService(args.data_dir)
    print("=== 새 내역 등록 (대화형 입력 · Ctrl+C 로 취소) ===")
    today = date.today().isoformat()
    date_value = _prompt("날짜 (YYYY-MM-DD)", validator=service.parse_date, default=today)
    type_value = _prompt("유형 (income/expense)", validator=service.normalize_type, default="expense")
    category_text = ", ".join(c.name for c in service.list_categories()) or "(등록된 카테고리가 없습니다)"
    print(f"등록된 카테고리: {category_text}")
    category_value = _prompt("카테고리", validator=service.require_category)
    amount_value = _prompt("금액 (원)", validator=service.parse_amount)
    memo_value = _prompt("메모 (선택)", validator=service.normalize_memo, allow_empty=True)
    tags_value = _prompt("태그 (선택, 쉼표로 구분)", validator=service.normalize_tags, allow_empty=True)
    tx = service.add_transaction(
        date_value, type_value, category_value, amount_value, memo_value, tags_value
    )
    print(f"[저장 완료] id={tx.id}")
    print(f"  {formatter.format_transaction_line(tx)}")
    return 0


@handle_errors
@log_execution
def cmd_list(args: argparse.Namespace) -> int:
    """list: 최신순 내역 목록(기본 20건, 제너레이터 스트리밍)."""
    service = BudgetService(args.data_dir)
    txs = service.list_transactions(limit=args.limit)  # limit 검증을 먼저 수행
    if not txs:
        print("등록된 내역이 없습니다. `add` 명령으로 첫 내역을 등록하세요.")
        return 0
    total = service.count_transactions()
    print(f"총 {total}건 중 최신 {len(txs)}건 (최신순)")
    print(formatter.render_transactions(txs))
    return 0


@handle_errors
@log_execution
def cmd_search(args: argparse.Namespace) -> int:
    """search: 기간·카테고리·유형·검색어·태그로 검색(최신순)."""
    service = BudgetService(args.data_dir)
    txs = service.search_transactions(
        from_date=args.from_date,
        to_date=args.to_date,
        category=args.category,
        type_=args.type,
        query=args.q,
        tag=args.tag,
        limit=args.limit,
    )
    if not txs:
        print("조건에 맞는 내역이 없습니다.")
        return 0
    print(f"검색 결과 {len(txs)}건 (최신순)")
    print(formatter.render_transactions(txs))
    return 0


@handle_errors
@log_execution
def cmd_summary(args: argparse.Namespace) -> int:
    """summary: 월 요약 + 예산 사용률·초과 경고 + 지출 TOP N."""
    service = BudgetService(args.data_dir)
    summary = service.summary(month=args.month, top=args.top)
    print(formatter.render_summary(summary))
    return 0


@handle_errors
@log_execution
def cmd_budget_set(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    budget = service.set_budget(args.month, args.amount)
    print(f"[예산 저장 완료] {budget.month} 예산 {formatter.format_won(budget.amount)}")
    return 0


@handle_errors
@log_execution
def cmd_budget_show(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    month = service.parse_month(args.month)
    budget = service.get_budget(month)
    if budget is None:
        raise NotFoundError(
            f"{month} 월에 설정된 예산이 없습니다.",
            hint=f"`budget set -month {month} -amount 500000` 로 예산을 설정하세요.",
        )
    print(f"{budget.month} 예산: {formatter.format_won(budget.amount)} (수정 {budget.updated_at or '-'})")
    return 0


@handle_errors
@log_execution
def cmd_budget_list(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    budgets = service.list_budgets()
    if not budgets:
        print("설정된 예산이 없습니다. `budget set -month YYYY-MM -amount 금액` 으로 설정하세요.")
        return 0
    print(f"총 {len(budgets)}개 월 예산")
    print(formatter.render_budgets(budgets))
    return 0


@handle_errors
@log_execution
def cmd_category_add(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    category = service.add_category(args.name)
    print(f"[카테고리 추가 완료] {category.name}")
    return 0


@handle_errors
@log_execution
def cmd_category_list(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    categories = service.list_categories()
    usage = service.category_usage()
    print(f"총 {len(categories)}개 카테고리")
    print(formatter.render_categories(categories, usage))
    return 0


@handle_errors
@log_execution
def cmd_category_remove(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    result = service.remove_category(args.name, replace_with=args.replace)
    if result.replacement:
        print(
            f"[카테고리 삭제 완료] {result.name} — 내역 {result.replaced_transactions}건, "
            f"반복 규칙 {result.replaced_rules}건을 '{result.replacement}'(으)로 대체한 뒤 삭제"
        )
    else:
        print(f"[카테고리 삭제 완료] {result.name}")
    return 0


@handle_errors
@log_execution
def cmd_update(args: argparse.Namespace) -> int:
    """update: 옵션으로 지정한 필드만 수정한다(대화형 입력 없음)."""
    service = BudgetService(args.data_dir)
    tx = service.update_transaction(
        args.id,
        date_value=args.date,
        type_value=args.type,
        category=args.category,
        amount=args.amount,
        memo=args.memo,
        tags=args.tags,
    )
    print(f"[수정 완료] id={tx.id}")
    print(f"  {formatter.format_transaction_line(tx)}")
    return 0


@handle_errors
@log_execution
def cmd_delete(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    tx = service.delete_transaction(args.id)
    print(f"[삭제 완료] id={tx.id}")
    print(f"  {formatter.format_transaction_line(tx)}")
    return 0


@handle_errors
@log_execution
def cmd_export(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    result = service.export_csv(
        args.out,
        month=args.month,
        from_date=args.from_date,
        to_date=args.to_date,
    )
    print(f"[내보내기 완료] {result.count}건 → {result.path}")
    return 0


@handle_errors
@log_execution
def cmd_import(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    source = args.file or args.path
    if not source:
        raise ValidationError(
            "가져올 CSV 파일 경로를 지정하세요.",
            hint="예) python -m budget_app import data.csv  또는  python -m budget_app import -file data.csv",
        )
    result = service.import_csv(source)
    print(f"[가져오기 완료] {result.imported}건 등록 (건너뜀 {result.skipped}건)")
    if result.new_categories:
        print(f"  새 카테고리 자동 등록: {', '.join(result.new_categories)}")
    for error in result.errors:
        print(f"[경고] {error}")
    return 0


@handle_errors
@log_execution
def cmd_backup(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    archive = service.backup(args.out)
    size = archive.stat().st_size
    print(f"[백업 완료] {archive} ({size:,} bytes)")
    return 0


@handle_errors
@log_execution
def cmd_recurring_add(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    rule = service.add_recurring(
        type_value=args.type,
        category=args.category,
        amount=args.amount,
        day=args.day,
        memo=args.memo,
        tags=args.tags,
    )
    label = TYPE_LABELS.get(rule.type, rule.type)
    print(
        f"[반복내역 등록 완료] id={rule.id} — 매월 {rule.day}일 · {label} · "
        f"{rule.category} · {formatter.format_won(rule.amount)}"
    )
    return 0


@handle_errors
@log_execution
def cmd_recurring_list(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    rules = service.list_recurring()
    print(f"총 {len(rules)}개 반복 내역")
    print(formatter.render_recurring(rules))
    return 0


@handle_errors
@log_execution
def cmd_recurring_apply(args: argparse.Namespace) -> int:
    service = BudgetService(args.data_dir)
    result = service.apply_recurring(args.month)
    if result.total_rules == 0:
        print("등록된 반복 내역이 없습니다. `recurring add` 로 먼저 등록하세요.")
        return 0
    if result.created_count == 0:
        print(
            f"[반복내역 적용] {result.month}: 새로 생성된 내역이 없습니다. "
            f"(이미 적용된 규칙 또는 비활성 규칙 {result.skipped}건)"
        )
        return 0
    print(f"[반복내역 적용] {result.month}: {result.created_count}건 생성, {result.skipped}건 건너뜀")
    print(f"  생성된 ID: {', '.join(result.created_ids)}")
    return 0


# ---------------------------------------------------------------------------
# 파서 구성
# ---------------------------------------------------------------------------
def build_parser() -> BudgetArgumentParser:
    parser = BudgetArgumentParser(
        prog=PROG,
        description="용돈기입장 CLI — Python 표준 라이브러리만 사용, JSONL 영구 저장(기본 ./data)",
        epilog=(
            "예시)  python -m budget_app add\n"
            "       python -m budget_app list -limit 10\n"
            "       python -m budget_app search -from 2026-12-01 -to 2026-12-31 -category food\n"
            "       python -m budget_app summary -month 2026-12 -top 3\n"
            "       python -m budget_app budget set -month 2026-12 -amount 500000"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
        allow_abbrev=False,
    )
    _add_help_option(parser)
    _add_data_dir_option(parser, suppress_default=False)
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # add ------------------------------------------------------------------
    p = _make_parser(sub, "add", "대화형 입력으로 새 내역 등록")
    p.set_defaults(handler=cmd_add)

    # list -----------------------------------------------------------------
    p = _make_parser(sub, "list", "최신순 내역 목록")
    p.add_argument("-limit", "--limit", dest="limit", type=int, default=20, metavar="N",
                   help="출력할 최대 건수 (기본 20)")
    p.set_defaults(handler=cmd_list)

    # search ---------------------------------------------------------------
    p = _make_parser(sub, "search", "기간·카테고리·유형·검색어·태그로 검색")
    p.add_argument("-from", "--from", dest="from_date", metavar="YYYY-MM-DD", help="시작일(포함)")
    p.add_argument("-to", "--to", dest="to_date", metavar="YYYY-MM-DD", help="종료일(포함)")
    p.add_argument("-category", "--category", dest="category", metavar="NAME", help="카테고리")
    p.add_argument("-type", "--type", dest="type", metavar="TYPE", help="income 또는 expense")
    p.add_argument("-q", "--q", dest="q", metavar="TEXT", help="검색어(메모·카테고리·태그·ID 부분 일치)")
    p.add_argument("-tag", "--tag", dest="tag", metavar="TAG", help="태그")
    p.add_argument("-limit", "--limit", dest="limit", type=int, default=None, metavar="N",
                   help="최대 건수 (기본 제한 없음)")
    p.set_defaults(handler=cmd_search)

    # summary --------------------------------------------------------------
    p = _make_parser(sub, "summary", "월 요약(총수입·총지출·잔액·예산 사용률·지출 TOP N)")
    p.add_argument("-month", "--month", dest="month", metavar="YYYY-MM", help="대상 월 (기본: 이번 달)")
    p.add_argument("-top", "--top", dest="top", type=int, default=3, metavar="N",
                   help="지출 상위 N개 카테고리 (기본 3)")
    p.set_defaults(handler=cmd_summary)

    # budget ---------------------------------------------------------------
    p = _make_parser(sub, "budget", "월 예산 설정/조회")
    budget_sub = p.add_subparsers(dest="budget_command", metavar="<subcommand>", required=True)
    bp = _make_parser(budget_sub, "set", "월 예산 설정(같은 달이면 덮어쓰기)")
    bp.add_argument("-month", "--month", dest="month", required=True, metavar="YYYY-MM", help="대상 월")
    bp.add_argument("-amount", "--amount", dest="amount", required=True, metavar="AMOUNT", help="예산 금액(원)")
    bp.set_defaults(handler=cmd_budget_set)
    bp = _make_parser(budget_sub, "show", "월 예산 조회")
    bp.add_argument("-month", "--month", dest="month", required=True, metavar="YYYY-MM", help="대상 월")
    bp.set_defaults(handler=cmd_budget_show)
    bp = _make_parser(budget_sub, "list", "설정된 모든 월 예산")
    bp.set_defaults(handler=cmd_budget_list)

    # category -------------------------------------------------------------
    p = _make_parser(sub, "category", "카테고리 추가/목록/삭제")
    category_sub = p.add_subparsers(dest="category_command", metavar="<subcommand>", required=True)
    cp = _make_parser(category_sub, "add", "카테고리 추가")
    cp.add_argument("name", metavar="NAME", help="카테고리 이름 (한글·영문·숫자·_·-, 20자 이하)")
    cp.set_defaults(handler=cmd_category_add)
    cp = _make_parser(category_sub, "list", "카테고리 목록과 사용 건수")
    cp.set_defaults(handler=cmd_category_list)
    cp = _make_parser(category_sub, "remove", "카테고리 삭제(사용 중이면 -replace 필요)")
    cp.add_argument("name", metavar="NAME", help="삭제할 카테고리 이름")
    cp.add_argument("-replace", "--replace", dest="replace", metavar="NAME", default=None,
                    help="사용 중인 내역을 옮길 대체 카테고리")
    cp.set_defaults(handler=cmd_category_remove)

    # update ---------------------------------------------------------------
    p = _make_parser(sub, "update", "옵션으로 지정한 필드만 수정(대화형 입력 없음)")
    p.add_argument("-id", "--id", dest="id", required=True, metavar="TX-ID", help="수정할 내역 ID (예: TX-000001)")
    p.add_argument("-date", "--date", dest="date", metavar="YYYY-MM-DD", help="새 날짜")
    p.add_argument("-type", "--type", dest="type", metavar="TYPE", help="새 유형(income/expense)")
    p.add_argument("-category", "--category", dest="category", metavar="NAME", help="새 카테고리")
    p.add_argument("-amount", "--amount", dest="amount", metavar="AMOUNT", help="새 금액")
    p.add_argument("-memo", "--memo", dest="memo", metavar="TEXT", help="새 메모")
    p.add_argument("-tags", "--tags", dest="tags", metavar="TAGS", help="새 태그(쉼표 구분, 빈 문자열이면 태그 제거)")
    p.set_defaults(handler=cmd_update)

    # delete ---------------------------------------------------------------
    p = _make_parser(sub, "delete", "내역 삭제")
    p.add_argument("-id", "--id", dest="id", required=True, metavar="TX-ID", help="삭제할 내역 ID")
    p.set_defaults(handler=cmd_delete)

    # export ---------------------------------------------------------------
    p = _make_parser(sub, "export", "CSV 내보내기(-month 또는 -from/-to 필수)")
    p.add_argument("-month", "--month", dest="month", metavar="YYYY-MM", help="대상 월")
    p.add_argument("-from", "--from", dest="from_date", metavar="YYYY-MM-DD", help="시작일(-to 와 함께)")
    p.add_argument("-to", "--to", dest="to_date", metavar="YYYY-MM-DD", help="종료일(-from 과 함께)")
    p.add_argument("-out", "--out", dest="out", metavar="FILE.csv", help="출력 파일 경로")
    p.set_defaults(handler=cmd_export)

    # import ---------------------------------------------------------------
    p = _make_parser(sub, "import", "CSV 가져오기(UTF-8, 헤더 date,type,category,amount,memo,tags)")
    p.add_argument("path", nargs="?", metavar="FILE.csv", help="가져올 CSV 파일 경로")
    p.add_argument("-file", "--file", "-in", "--in", dest="file", metavar="FILE.csv",
                   help="가져올 CSV 파일 경로 (위치 인자 대신)")
    p.set_defaults(handler=cmd_import)

    # backup ---------------------------------------------------------------
    p = _make_parser(sub, "backup", "타임스탬프 ZIP 백업 생성")
    p.add_argument("-out", "--out", dest="out", metavar="DIR", help="백업 저장 폴더 (기본: <data-dir>/backups)")
    p.set_defaults(handler=cmd_backup)

    # recurring ------------------------------------------------------------
    p = _make_parser(sub, "recurring", "반복 내역 등록/목록/적용")
    recurring_sub = p.add_subparsers(dest="recurring_command", metavar="<subcommand>", required=True)
    rp = _make_parser(recurring_sub, "add", "매월 반복될 내역 규칙 등록")
    rp.add_argument("-type", "--type", dest="type", required=True, metavar="TYPE", help="income 또는 expense")
    rp.add_argument("-category", "--category", dest="category", required=True, metavar="NAME", help="카테고리")
    rp.add_argument("-amount", "--amount", dest="amount", required=True, metavar="AMOUNT", help="금액(원)")
    rp.add_argument("-day", "--day", dest="day", default=1, metavar="1-31", help="매월 며칠에 생성할지 (기본 1)")
    rp.add_argument("-memo", "--memo", dest="memo", default="", metavar="TEXT", help="메모")
    rp.add_argument("-tags", "--tags", dest="tags", default="", metavar="TAGS", help="태그(쉼표 구분)")
    rp.set_defaults(handler=cmd_recurring_add)
    rp = _make_parser(recurring_sub, "list", "반복 내역 규칙 목록")
    rp.set_defaults(handler=cmd_recurring_list)
    rp = _make_parser(recurring_sub, "apply", "특정 월에 반복 내역 생성(이미 적용된 달은 건너뜀)")
    rp.add_argument("-month", "--month", dest="month", required=True, metavar="YYYY-MM", help="적용할 월")
    rp.set_defaults(handler=cmd_recurring_apply)

    return parser


# ---------------------------------------------------------------------------
# 로깅 설정과 main
# ---------------------------------------------------------------------------
def configure_logging(data_dir: str | Path) -> None:
    """``<data_dir>/logs/app.log`` 에 실행 로그를 기록하도록 ``budget_app`` 로거를 설정한다."""
    target = Path(data_dir) / "logs" / "app.log"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        resolved = target.resolve()
    except OSError:
        return
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        if isinstance(handler, logging.FileHandler):
            try:
                same = Path(handler.baseFilename) == resolved
            except Exception:  # noqa: BLE001
                same = False
            if not same:
                logger.removeHandler(handler)
                handler.close()
    if any(isinstance(h, logging.FileHandler) and Path(h.baseFilename) == resolved for h in logger.handlers):
        return
    try:
        file_handler = logging.FileHandler(resolved, encoding="utf-8")
    except OSError:
        return
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(file_handler)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 진입점. 종료 코드를 정수로 반환한다."""
    parser = build_parser()
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    try:
        args = parser.parse_args(raw_argv)
    except UsageError as exc:
        print(f"[오류] {exc.message}", file=sys.stderr)
        if exc.hint:
            print(f"[힌트] {exc.hint}", file=sys.stderr)
        return exc.exit_code
    except SystemExit as exc:  # -help / --help
        code = exc.code
        return code if isinstance(code, int) else 0

    if not getattr(args, "command", None):
        parser.print_help()
        print("[오류] 명령이 지정되지 않았습니다.", file=sys.stderr)
        print("[힌트] 위 도움말을 참고해 명령을 입력하세요. 예) python -m budget_app list", file=sys.stderr)
        return 2

    configure_logging(args.data_dir)
    logger.info("===== 명령 실행: %s (argv=%s) =====", args.command, raw_argv)
    handler = getattr(args, "handler", None)
    if handler is None:  # 방어적 처리(하위 명령 누락)
        print(f"[오류] '{args.command}' 뒤에 하위 명령이 필요합니다.", file=sys.stderr)
        print(f"[힌트] `python -m budget_app {args.command} -help` 로 하위 명령을 확인하세요.", file=sys.stderr)
        return 2
    return handler(args)
