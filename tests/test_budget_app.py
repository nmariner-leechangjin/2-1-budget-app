"""용돈기입장(budget_app) 단위·통합 테스트.

표준 라이브러리 ``unittest`` 만 사용한다. 실행::

    python -m unittest discover -s tests -v
    # 또는 프로젝트 루트에서
    python -m unittest tests.test_budget_app -v

테스트 범위
-----------
* 모델 직렬화/값 객체
* 저장소: 제너레이터 스트리밍, 원자적 쓰기(.tmp → os.replace), 손상 줄 내성
* 서비스: CRUD, 검증, 검색, 요약, 예산 사용률/초과, 카테고리, CSV 입출력, 백업, 반복 내역
* 데코레이터: @handle_errors / @log_execution / @measure_time
* 포맷터: 한글 폭 정렬 테이블, 요약 출력, 예산 막대
* CLI: 종료 코드, 단일/이중 대시 옵션, 대화형 입력, 오류 메시지(스택트레이스 금지)
* 실제 서브프로세스 실행(python -m budget_app)
"""
from __future__ import annotations

import contextlib
import csv
import inspect
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from budget_app import __version__  # noqa: E402
from budget_app.cli import build_parser, main  # noqa: E402
from budget_app.decorators import handle_errors, log_execution, measure_time  # noqa: E402
from budget_app.errors import (  # noqa: E402
    BudgetAppError,
    CategoryInUseError,
    NotFoundError,
    StorageError,
    UsageError,
    ValidationError,
)
from budget_app.formatter import (  # noqa: E402
    display_width,
    format_won,
    pad,
    render_bar,
    render_budgets,
    render_categories,
    render_recurring,
    render_summary,
    render_table,
    render_transactions,
    truncate,
)
from budget_app.models import (  # noqa: E402
    CSV_HEADER,
    DEFAULT_CATEGORIES,
    Budget,
    Category,
    RecurringRule,
    Summary,
    Transaction,
)
from budget_app.service import BudgetService  # noqa: E402
from budget_app.storage import (  # noqa: E402
    BudgetStore,
    CategoryStore,
    MetaStore,
    RecurringStore,
    TransactionRepository,
    atomic_write_text,
    iter_jsonl,
    write_jsonl,
)

logger = logging.getLogger("budget_app")


def _reset_budget_logger() -> None:
    """CLI 테스트가 남긴 FileHandler 를 정리한다(임시 폴더 삭제 후 로깅 오류 방지)."""
    for handler in list(logger.handlers):
        if isinstance(handler, logging.FileHandler):
            logger.removeHandler(handler)
            handler.close()
    logger.propagate = True


class TempDirTestCase(unittest.TestCase):
    """임시 데이터 폴더를 만들고 정리하는 공통 베이스."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "data"
        self.service = BudgetService(self.data_dir)

    def tearDown(self) -> None:
        _reset_budget_logger()
        self._tmp.cleanup()

    def add_sample(self, **overrides):
        kwargs = dict(
            date_value="2026-12-01",
            type_value="expense",
            category="food",
            amount=12000,
            memo="점심",
            tags="점심,외식",
        )
        kwargs.update(overrides)
        return self.service.add_transaction(**kwargs)


# ===========================================================================
# 1. 모델
# ===========================================================================
class ModelTests(unittest.TestCase):
    def test_transaction_roundtrip(self) -> None:
        tx = Transaction(
            id="TX-000001",
            date="2026-12-19",
            type="expense",
            category="food",
            amount=12000,
            memo="점심",
            tags=["점심", "외식"],
            created_at="2026-12-19T19:00:00",
        )
        data = tx.to_dict()
        self.assertEqual(
            list(data.keys()),
            ["id", "date", "type", "category", "amount", "memo", "tags", "created_at"],
        )
        self.assertEqual(Transaction.from_dict(data), tx)
        self.assertEqual(tx.type_label, "지출")
        self.assertEqual(tx.sort_key, ("2026-12-19", "TX-000001"))

    def test_transaction_from_dict_rejects_bad_type_and_amount(self) -> None:
        base = {"id": "TX-000001", "date": "2026-12-19", "type": "expense", "category": "food", "amount": 100}
        with self.assertRaises(ValueError):
            Transaction.from_dict({**base, "type": "transfer"})
        with self.assertRaises(ValueError):
            Transaction.from_dict({**base, "amount": "100"})
        with self.assertRaises(ValueError):
            Transaction.from_dict({**base, "amount": True})
        with self.assertRaises(ValueError):
            Transaction.from_dict({**base, "tags": "not-a-list"})

    def test_category_budget_recurring_roundtrip(self) -> None:
        category = Category(name="food", created_at="2026-12-19T19:00:00")
        self.assertEqual(Category.from_dict(category.to_dict()), category)
        with self.assertRaises(ValueError):
            Category.from_dict({"name": "   "})

        budget = Budget(month="2026-12", amount=500000, updated_at="2026-12-19T19:00:00")
        self.assertEqual(Budget.from_dict(budget.to_dict()), budget)

        rule = RecurringRule(
            id="RC-000001",
            type="expense",
            category="rent",
            amount=500000,
            day=25,
            memo="월세",
            tags=["고정"],
            applied_months=["2026-12"],
            created_at="2026-12-19T19:00:00",
        )
        self.assertEqual(RecurringRule.from_dict(rule.to_dict()), rule)
        with self.assertRaises(ValueError):
            RecurringRule.from_dict({**rule.to_dict(), "type": "x"})

    def test_summary_value_properties(self) -> None:
        empty = Summary(month="2026-11", transaction_count=0, total_income=0, total_expense=0, balance=0)
        self.assertFalse(empty.has_data)
        self.assertIsNone(empty.usage_percent)
        self.assertFalse(empty.is_over_budget)
        self.assertIsNone(empty.remaining_budget)

        summary = Summary(
            month="2026-12",
            transaction_count=3,
            total_income=1000000,
            total_expense=120000,
            balance=880000,
            budget=Budget(month="2026-12", amount=100000),
            top_expenses=[("food", 120000, 3)],
        )
        self.assertTrue(summary.has_data)
        self.assertAlmostEqual(summary.usage_percent, 120.0)
        self.assertTrue(summary.is_over_budget)
        self.assertEqual(summary.over_amount, 20000)
        self.assertEqual(summary.remaining_budget, -20000)

    def test_constants(self) -> None:
        self.assertEqual(DEFAULT_CATEGORIES, ("food", "transport", "rent", "salary", "etc"))
        self.assertEqual(CSV_HEADER, ("date", "type", "category", "amount", "memo", "tags"))
        self.assertTrue(__version__)


# ===========================================================================
# 2. 저장소
# ===========================================================================
class StorageTests(TempDirTestCase):
    def test_atomic_write_creates_file_and_leaves_no_tmp(self) -> None:
        target = self.tmp_path / "sub" / "sample.jsonl"
        write_jsonl(target, [{"a": 1}, {"b": "한글"}])
        self.assertTrue(target.exists())
        self.assertFalse(target.with_name(target.name + ".tmp").exists())
        lines = target.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, ['{"a": 1}', '{"b": "한글"}'])

    def test_atomic_write_failure_keeps_original_and_removes_tmp(self) -> None:
        target = self.tmp_path / "data.jsonl"
        write_jsonl(target, [{"v": "원본"}])
        original = target.read_text(encoding="utf-8")
        with mock.patch("budget_app.storage.os.replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(StorageError) as ctx:
                write_jsonl(target, [{"v": "새값"}])
        self.assertIn("저장하지 못했습니다", ctx.exception.message)
        self.assertTrue(ctx.exception.hint)
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        self.assertFalse(target.with_name(target.name + ".tmp").exists())

    def test_atomic_write_generator_error_keeps_original(self) -> None:
        target = self.tmp_path / "data.jsonl"
        write_jsonl(target, [{"v": "원본"}])

        def bad_records():
            yield {"v": "첫줄"}
            raise RuntimeError("생성 중 오류")

        with self.assertRaises(RuntimeError):
            write_jsonl(target, bad_records())
        self.assertEqual(json.loads(target.read_text(encoding="utf-8").strip()), {"v": "원본"})
        self.assertFalse(target.with_name(target.name + ".tmp").exists())

    def test_atomic_write_text_helper(self) -> None:
        target = self.tmp_path / "plain.txt"
        atomic_write_text(target, lambda fp: fp.write("hello"))
        self.assertEqual(target.read_text(encoding="utf-8"), "hello")
        self.assertEqual(list(target.parent.glob("*.tmp")), [])

    def test_iter_jsonl_is_generator_and_skips_corrupt_lines(self) -> None:
        path = self.tmp_path / "mixed.jsonl"
        path.write_text(
            '{"id": 1}\n'
            "not json\n"
            "\n"
            "[1, 2, 3]\n"
            '{"id": 2}\n',
            encoding="utf-8",
        )
        gen = iter_jsonl(path)
        self.assertTrue(inspect.isgenerator(gen))
        self.assertEqual(list(gen), [{"id": 1}, {"id": 2}])

    def test_iter_jsonl_missing_file_is_empty(self) -> None:
        self.assertEqual(list(iter_jsonl(self.tmp_path / "nope.jsonl")), [])

    def test_repository_streaming_roundtrip_and_skips_broken_record(self) -> None:
        repo = TransactionRepository(self.data_dir)
        tx1 = Transaction(id=repo.next_id(), date="2026-12-01", type="expense", category="food", amount=1000)
        tx2 = Transaction(id=repo.next_id(), date="2026-12-02", type="income", category="salary", amount=2000)
        repo.add(tx1)
        repo.add(tx2)
        with repo.path.open("a", encoding="utf-8") as fp:
            fp.write('{"id": "TX-999999", "broken": true}\n')
        gen = repo.iter_all()
        self.assertTrue(inspect.isgenerator(gen))
        self.assertEqual(list(gen), [tx1, tx2])
        self.assertEqual(repo.count(), 2)
        self.assertIsNotNone(repo.find("TX-000002"))
        self.assertIsNone(repo.find("TX-123456"))
        self.assertEqual(tx1.id, "TX-000001")
        self.assertEqual(tx2.id, "TX-000002")

    def test_repository_ids_are_not_reused_after_delete(self) -> None:
        repo = TransactionRepository(self.data_dir)
        first = Transaction(id=repo.next_id(), date="2026-12-01", type="expense", category="food", amount=1000)
        second = Transaction(id=repo.next_id(), date="2026-12-02", type="expense", category="food", amount=1000)
        repo.add(first)
        repo.add(second)
        repo.delete(second.id)
        self.assertEqual(repo.next_id(), "TX-000003")

    def test_repository_update_delete_missing_raise(self) -> None:
        repo = TransactionRepository(self.data_dir)
        ghost = Transaction(id="TX-000009", date="2026-12-01", type="expense", category="food", amount=1)
        with self.assertRaises(NotFoundError):
            repo.update(ghost)
        with self.assertRaises(NotFoundError):
            repo.delete("TX-000009")

    def test_category_store_ensure_defaults_only_once(self) -> None:
        store = CategoryStore(self.tmp_path / "cat")
        created = store.ensure_defaults()
        self.assertEqual([c.name for c in created], list(DEFAULT_CATEGORIES))
        self.assertTrue(store.path.exists())
        # 두 번째 호출은 아무것도 만들지 않는다
        self.assertEqual(store.ensure_defaults(), [])
        store.remove("food")
        self.assertEqual(store.ensure_defaults(), [])  # 파일이 있으므로 다시 만들지 않음
        self.assertNotIn("food", store.list_names())

    def test_budget_store_set_overwrites_same_month(self) -> None:
        store = BudgetStore(self.tmp_path / "bud")
        store.set(Budget(month="2026-12", amount=100))
        store.set(Budget(month="2026-11", amount=50))
        store.set(Budget(month="2026-12", amount=300))
        budgets = store.list_all()
        self.assertEqual([(b.month, b.amount) for b in budgets], [("2026-11", 50), ("2026-12", 300)])
        self.assertEqual(store.get("2026-12").amount, 300)
        self.assertIsNone(store.get("2026-10"))

    def test_meta_store_bump_with_floor(self) -> None:
        meta = MetaStore(self.tmp_path / "meta")
        self.assertEqual(meta.bump("seq", floor=5), 6)
        self.assertEqual(meta.bump("seq", floor=0), 7)
        self.assertEqual(meta.get("seq"), 7)
        self.assertTrue(meta.path.exists())

    def test_meta_store_corrupt_file_recovers(self) -> None:
        meta = MetaStore(self.tmp_path / "meta2")
        meta.path.parent.mkdir(parents=True, exist_ok=True)
        meta.path.write_text("{not valid json", encoding="utf-8")
        self.assertEqual(meta.get("seq"), 0)
        self.assertEqual(meta.bump("seq", floor=2), 3)

    def test_recurring_store_ids(self) -> None:
        store = RecurringStore(self.tmp_path / "rec")
        self.assertEqual(store.next_id(), "RC-000001")
        rule = RecurringRule(id="RC-000001", type="expense", category="rent", amount=1000, day=1)
        store.add(rule)
        self.assertEqual(store.next_id(), "RC-000002")
        self.assertEqual(store.load_all(), [rule])


# ===========================================================================
# 3. 서비스 — 내역 CRUD, 검증, 검색, 요약, 예산, 카테고리
# ===========================================================================
class ServiceTransactionTests(TempDirTestCase):
    def test_default_categories_created_on_first_run(self) -> None:
        path = self.data_dir / "categories.jsonl"
        self.assertTrue(path.exists())
        self.assertEqual(self.service.categories.list_names(), list(DEFAULT_CATEGORIES))
        names = [json.loads(line)["name"] for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(names, ["food", "transport", "rent", "salary", "etc"])

    def test_add_transaction_persists_jsonl_and_prints_format(self) -> None:
        tx = self.add_sample()
        self.assertEqual(tx.id, "TX-000001")
        self.assertEqual(tx.type, "expense")
        self.assertEqual(tx.tags, ["점심", "외식"])
        self.assertTrue(tx.created_at)
        path = self.data_dir / "transactions.jsonl"
        record = json.loads(path.read_text(encoding="utf-8").strip())
        self.assertEqual(record["id"], "TX-000001")
        self.assertEqual(record["amount"], 12000)
        self.assertEqual(record["memo"], "점심")
        self.assertEqual(record["tags"], ["점심", "외식"])
        self.assertFalse((self.data_dir / "transactions.jsonl.tmp").exists())

    def test_ids_increment_and_persist_across_service_instances(self) -> None:
        self.add_sample()
        self.add_sample(date_value="2026-12-02")
        again = BudgetService(self.data_dir)
        third = again.add_transaction("2026-12-03", "income", "salary", 3000000, "월급", "")
        self.assertEqual(third.id, "TX-000003")

    def test_add_accepts_korean_type_alias_and_amount_formats(self) -> None:
        tx = self.add_sample(type_value="수입", category="Salary", amount="3,000,000원", tags="#월급, 고정")
        self.assertEqual(tx.type, "income")
        self.assertEqual(tx.category, "salary")
        self.assertEqual(tx.amount, 3000000)
        self.assertEqual(tx.tags, ["월급", "고정"])

    def test_add_validation_errors(self) -> None:
        cases = [
            dict(date_value="2026-13-01"),
            dict(date_value="2026/12/01"),
            dict(date_value=""),
            dict(type_value="transfer"),
            dict(category="unknown"),
            dict(category="bad name!"),
            dict(amount="abc"),
            dict(amount=0),
            dict(amount=-100),
            dict(amount="1.5"),
            dict(amount=10**15),
            dict(tags=",".join(f"tag{i}" for i in range(11))),
            dict(tags="가" * 21),
            dict(memo="가" * 201),
        ]
        for index, override in enumerate(cases):
            with self.subTest(override=override):
                with self.assertRaises(ValidationError) as ctx:
                    self.add_sample(**override)
                self.assertTrue(ctx.exception.message)
                self.assertTrue(ctx.exception.hint)
        # 실패한 입력은 파일에 남지 않는다
        self.assertEqual(self.service.count_transactions(), 0)

    def test_validation_error_includes_hint(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            self.service.add_transaction("2026-12-01", "expense", "nope", 1000)
        self.assertIn("등록되지 않은 카테고리", ctx.exception.message)
        self.assertIn("category add nope", ctx.exception.hint)

    def test_parse_helpers_normalize(self) -> None:
        self.assertEqual(BudgetService.parse_date("2026-1-5"), "2026-01-05")
        self.assertEqual(BudgetService.parse_month("2026-1"), "2026-01")
        self.assertEqual(BudgetService.parse_amount("12,000원"), 12000)
        self.assertEqual(BudgetService.normalize_tags("a, b c;#a"), ["a", "b", "c"])
        self.assertEqual(BudgetService.normalize_transaction_id("1"), "TX-000001")
        self.assertEqual(BudgetService.normalize_transaction_id("tx-12"), "TX-000012")
        self.assertEqual(BudgetService.parse_day("31"), 31)
        with self.assertRaises(ValidationError):
            BudgetService.parse_day("32")
        with self.assertRaises(ValidationError):
            BudgetService.parse_month("2026-13")
        with self.assertRaises(ValidationError):
            BudgetService.parse_month("2026-12-01")

    def test_list_transactions_latest_first_and_limit(self) -> None:
        self.add_sample(date_value="2026-12-01", memo="첫째")
        self.add_sample(date_value="2026-12-05", memo="둘째")
        self.add_sample(date_value="2026-12-03", memo="셋째")
        self.add_sample(date_value="2026-12-05", memo="넷째")  # 같은 날짜는 ID 내림차순
        listed = self.service.list_transactions()
        self.assertEqual([tx.memo for tx in listed], ["넷째", "둘째", "셋째", "첫째"])
        top2 = self.service.list_transactions(limit=2)
        self.assertEqual([tx.memo for tx in top2], ["넷째", "둘째"])
        with self.assertRaises(ValidationError):
            self.service.list_transactions(limit=0)
        self.assertEqual(self.service.count_transactions(), 4)

    def test_search_filters(self) -> None:
        self.add_sample(date_value="2026-12-01", category="food", amount=12000, memo="점심 김치찌개", tags="점심,한식")
        self.add_sample(date_value="2026-12-10", category="transport", amount=1500, memo="버스", tags="출근")
        self.add_sample(date_value="2026-12-15", type_value="income", category="salary", amount=3000000, memo="12월 월급", tags="월급")
        self.add_sample(date_value="2027-01-02", category="food", amount=8000, memo="신년 점심", tags="점심")

        self.assertEqual(len(self.service.search_transactions()), 4)
        by_range = self.service.search_transactions(from_date="2026-12-01", to_date="2026-12-31")
        self.assertEqual([tx.memo for tx in by_range], ["12월 월급", "버스", "점심 김치찌개"])
        self.assertEqual(len(self.service.search_transactions(from_date="2026-12-10")), 3)
        self.assertEqual(len(self.service.search_transactions(to_date="2026-12-01")), 1)
        self.assertEqual(
            [tx.memo for tx in self.service.search_transactions(category="food")],
            ["신년 점심", "점심 김치찌개"],
        )
        self.assertEqual(
            [tx.memo for tx in self.service.search_transactions(type_="income")],
            ["12월 월급"],
        )
        self.assertEqual(
            [tx.memo for tx in self.service.search_transactions(query="김치")],
            ["점심 김치찌개"],
        )
        self.assertEqual(
            [tx.memo for tx in self.service.search_transactions(query="월급")],
            ["12월 월급"],
        )
        self.assertEqual(
            [tx.memo for tx in self.service.search_transactions(tag="점심")],
            ["신년 점심", "점심 김치찌개"],
        )
        self.assertEqual(
            [tx.memo for tx in self.service.search_transactions(tag="#출근")],
            ["버스"],
        )
        combined = self.service.search_transactions(
            from_date="2026-12-01", to_date="2026-12-31", category="food", type_="expense", query="점심", tag="한식"
        )
        self.assertEqual([tx.memo for tx in combined], ["점심 김치찌개"])
        limited = self.service.search_transactions(limit=1)
        self.assertEqual([tx.memo for tx in limited], ["신년 점심"])
        self.assertEqual(self.service.search_transactions(category="rent"), [])

    def test_search_validation(self) -> None:
        with self.assertRaises(ValidationError):
            self.service.search_transactions(from_date="2026-12-31", to_date="2026-12-01")
        with self.assertRaises(ValidationError):
            self.service.search_transactions(from_date="2026-13-01")
        with self.assertRaises(ValidationError):
            self.service.search_transactions(type_="oops")
        with self.assertRaises(ValidationError):
            self.service.search_transactions(limit=0)

    def test_summary_totals_top_and_no_data(self) -> None:
        self.add_sample(date_value="2026-12-01", category="food", amount=12000)
        self.add_sample(date_value="2026-12-02", category="food", amount=8000)
        self.add_sample(date_value="2026-12-03", category="transport", amount=1500)
        self.add_sample(date_value="2026-12-04", category="rent", amount=500000)
        self.add_sample(date_value="2026-12-05", type_value="income", category="salary", amount=3000000)
        self.add_sample(date_value="2027-01-01", category="food", amount=99999)  # 다른 달

        summary = self.service.summary(month="2026-12", top=2)
        self.assertEqual(summary.month, "2026-12")
        self.assertEqual(summary.transaction_count, 5)
        self.assertEqual(summary.total_income, 3000000)
        self.assertEqual(summary.total_expense, 521500)
        self.assertEqual(summary.balance, 2478500)
        self.assertEqual(
            summary.top_expenses,
            [("rent", 500000, 1), ("food", 20000, 2)],
        )
        self.assertIsNone(summary.budget)
        self.assertTrue(summary.has_data)

        empty = self.service.summary(month="2026-11")
        self.assertFalse(empty.has_data)
        self.assertEqual(empty.transaction_count, 0)

        no_top = self.service.summary(month="2026-12", top=0)
        self.assertEqual(no_top.top_expenses, [])

        with self.assertRaises(ValidationError):
            self.service.summary(month="2026-12", top=-1)
        with self.assertRaises(ValidationError):
            self.service.summary(month="12-2026")

    def test_summary_with_budget_usage_and_over_warning(self) -> None:
        self.add_sample(date_value="2026-12-01", amount=80000)
        self.service.set_budget("2026-12", 100000)
        summary = self.service.summary(month="2026-12")
        self.assertAlmostEqual(summary.usage_percent, 80.0)
        self.assertFalse(summary.is_over_budget)
        self.assertEqual(summary.remaining_budget, 20000)

        self.add_sample(date_value="2026-12-02", amount=50000)
        over = self.service.summary(month="2026-12")
        self.assertAlmostEqual(over.usage_percent, 130.0)
        self.assertTrue(over.is_over_budget)
        self.assertEqual(over.over_amount, 30000)
        rendered = render_summary(over)
        self.assertIn("[경고] 예산 초과!", rendered)
        self.assertIn("30,000원 초과", rendered)
        self.assertIn("130.0%", rendered)

    def test_budget_set_get_persist_overwrite(self) -> None:
        budget = self.service.set_budget("2026-12", "500,000")
        self.assertEqual(budget.amount, 500000)
        self.assertEqual(budget.month, "2026-12")
        again = BudgetService(self.data_dir)
        self.assertEqual(again.get_budget("2026-12").amount, 500000)
        again.set_budget("2026-12", 700000)
        self.assertEqual(self.service.get_budget("2026-12").amount, 700000)
        self.assertEqual(len(self.service.list_budgets()), 1)
        self.assertEqual(
            [json.loads(line)["month"] for line in (self.data_dir / "budgets.jsonl").read_text(encoding="utf-8").splitlines()],
            ["2026-12"],
        )
        with self.assertRaises(ValidationError):
            self.service.set_budget("2026-12", 0)
        with self.assertRaises(ValidationError):
            self.service.set_budget("bad", 1000)
        with self.assertRaises(ValidationError):
            self.service.get_budget("bad")

    def test_update_transaction_partial_fields_and_atomic(self) -> None:
        tx = self.add_sample()
        updated = self.service.update_transaction(tx.id, amount="15000", memo="  점심  특식 ", tags="")
        self.assertEqual(updated.id, tx.id)
        self.assertEqual(updated.amount, 15000)
        self.assertEqual(updated.memo, "점심 특식")
        self.assertEqual(updated.tags, [])
        self.assertEqual(updated.date, "2026-12-01")  # 지정 안 한 필드는 유지
        self.assertEqual(updated.category, "food")
        self.assertEqual(updated.type, "expense")
        self.assertFalse((self.data_dir / "transactions.jsonl.tmp").exists())
        reloaded = BudgetService(self.data_dir).search_transactions()[0]
        self.assertEqual(reloaded.amount, 15000)
        self.assertEqual(reloaded.memo, "점심 특식")

        updated2 = self.service.update_transaction(tx.id, date_value="2026-12-09", type_value="income", category="etc", memo="수정", tags="a,b")
        self.assertEqual((updated2.date, updated2.type, updated2.category, updated2.memo, updated2.tags), ("2026-12-09", "income", "etc", "수정", ["a", "b"]))
        # 숫자만으로도 ID 지정 가능
        short = self.service.update_transaction("1", memo="숫자 ID")
        self.assertEqual(short.memo, "숫자 ID")

    def test_update_transaction_errors_leave_data_intact(self) -> None:
        tx = self.add_sample()
        original_text = (self.data_dir / "transactions.jsonl").read_text(encoding="utf-8")
        with self.assertRaises(ValidationError):
            self.service.update_transaction(tx.id)  # 수정 항목 없음
        with self.assertRaises(NotFoundError):
            self.service.update_transaction("TX-999999", memo="x")
        with self.assertRaises(ValidationError):
            self.service.update_transaction("not-an-id", memo="x")
        with self.assertRaises(ValidationError):
            self.service.update_transaction(tx.id, category="unknown")  # 검증 실패 → 저장 안 됨
        with self.assertRaises(ValidationError):
            self.service.update_transaction(tx.id, amount=-5)
        self.assertEqual((self.data_dir / "transactions.jsonl").read_text(encoding="utf-8"), original_text)

    def test_update_transaction_atomic_replace_failure_keeps_original(self) -> None:
        tx = self.add_sample()
        original_text = (self.data_dir / "transactions.jsonl").read_text(encoding="utf-8")
        with mock.patch("budget_app.storage.os.replace", side_effect=OSError(5, "I/O error")):
            with self.assertRaises(StorageError):
                self.service.update_transaction(tx.id, amount=1)
        self.assertEqual((self.data_dir / "transactions.jsonl").read_text(encoding="utf-8"), original_text)
        self.assertFalse((self.data_dir / "transactions.jsonl.tmp").exists())
        self.assertEqual(self.service.search_transactions()[0].amount, 12000)

    def test_delete_transaction(self) -> None:
        first = self.add_sample()
        second = self.add_sample(date_value="2026-12-02")
        removed = self.service.delete_transaction(first.id)
        self.assertEqual(removed.id, first.id)
        self.assertEqual([tx.id for tx in self.service.search_transactions()], [second.id])
        self.assertFalse((self.data_dir / "transactions.jsonl.tmp").exists())
        with self.assertRaises(NotFoundError) as ctx:
            self.service.delete_transaction(first.id)
        self.assertIn("찾을 수 없습니다", ctx.exception.message)
        with self.assertRaises(ValidationError):
            self.service.delete_transaction("bad-id")
        remaining = (self.data_dir / "transactions.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(remaining), 1)

    def test_category_add_list_usage_remove(self) -> None:
        added = self.service.add_category("  Cafe ")
        self.assertEqual(added.name, "cafe")
        self.assertIn("cafe", [c.name for c in self.service.list_categories()])
        with self.assertRaises(ValidationError):
            self.service.add_category("cafe")
        with self.assertRaises(ValidationError):
            self.service.add_category("bad name!")
        self.add_sample(category="cafe", amount=5000)
        usage = self.service.category_usage()
        self.assertEqual(usage.get("cafe"), 1)

        # 사용 중인 카테고리는 삭제할 수 없다
        with self.assertRaises(CategoryInUseError):
            self.service.remove_category("cafe")
        self.assertIn("cafe", self.service.categories.list_names())
        # 사용하지 않는 카테고리는 바로 삭제된다
        self.service.add_category("hobby")
        removed = self.service.remove_category("hobby")
        self.assertEqual(removed.name, "hobby")
        self.assertEqual(removed.replaced_transactions, 0)
        self.assertNotIn("hobby", self.service.categories.list_names())
        with self.assertRaises(NotFoundError):
            self.service.remove_category("hobby")

    def test_remove_category_in_use_blocked_then_replaced(self) -> None:
        self.add_sample(category="food", memo="첫째")
        self.add_sample(category="food", memo="둘째", date_value="2026-12-02")
        self.add_sample(category="transport", memo="버스")
        self.service.add_recurring(type_value="expense", category="food", amount=30000, day=3, memo="식대 규칙")

        with self.assertRaises(CategoryInUseError) as ctx:
            self.service.remove_category("food")
        self.assertIn("사용 중", ctx.exception.message)
        self.assertIn("내역 2건", ctx.exception.message)
        self.assertIn("-replace", ctx.exception.hint)
        self.assertIn("food", self.service.categories.list_names())  # 삭제되지 않음

        with self.assertRaises(ValidationError):
            self.service.remove_category("food", replace_with="food")
        with self.assertRaises(ValidationError):
            self.service.remove_category("food", replace_with="not-exist")

        result = self.service.remove_category("food", replace_with="etc")
        self.assertEqual(result.replacement, "etc")
        self.assertEqual(result.replaced_transactions, 2)
        self.assertEqual(result.replaced_rules, 1)
        self.assertNotIn("food", self.service.categories.list_names())
        categories = {tx.memo: tx.category for tx in self.service.search_transactions()}
        self.assertEqual(categories["첫째"], "etc")
        self.assertEqual(categories["둘째"], "etc")
        self.assertEqual(categories["버스"], "transport")
        self.assertEqual(self.service.list_recurring()[0].category, "etc")
        self.assertFalse((self.data_dir / "transactions.jsonl.tmp").exists())
        self.assertFalse((self.data_dir / "recurring.jsonl.tmp").exists())

    def test_removed_default_category_is_not_recreated(self) -> None:
        self.service.remove_category("etc")
        reloaded = BudgetService(self.data_dir)
        self.assertNotIn("etc", reloaded.categories.list_names())
        with self.assertRaises(ValidationError):
            reloaded.add_transaction("2026-12-01", "expense", "etc", 100)


# ===========================================================================
# 4. 서비스 — CSV 입출력, 백업, 반복 내역
# ===========================================================================
class ServiceIOTests(TempDirTestCase):
    def test_export_requires_range(self) -> None:
        self.add_sample()
        with self.assertRaises(ValidationError) as ctx:
            self.service.export_csv(self.tmp_path / "a.csv")
        self.assertIn("범위", ctx.exception.message)
        with self.assertRaises(ValidationError):
            self.service.export_csv(self.tmp_path / "a.csv", from_date="2026-12-01")
        with self.assertRaises(ValidationError):
            self.service.export_csv(self.tmp_path / "a.csv", to_date="2026-12-31")
        with self.assertRaises(ValidationError):
            self.service.export_csv(self.tmp_path / "a.csv", from_date="2026-12-31", to_date="2026-12-01")

    def test_export_month_csv_schema(self) -> None:
        self.add_sample(date_value="2026-12-05", amount=15000, memo="점심, 특식", tags="점심,외식")
        self.add_sample(date_value="2026-12-01", type_value="income", category="salary", amount=3000000, memo="월급", tags="")
        self.add_sample(date_value="2027-01-01", amount=1, memo="다른 달", tags="")
        out = self.tmp_path / "out" / "december.csv"
        result = self.service.export_csv(out, month="2026-12")
        self.assertEqual(result.count, 2)
        self.assertEqual(result.path, out)
        self.assertFalse(out.with_name(out.name + ".tmp").exists())
        text = out.read_text(encoding="utf-8")
        self.assertFalse(text.startswith("\ufeff"))  # UTF-8 (BOM 없음)
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(tuple(rows[0]), CSV_HEADER)
        self.assertEqual(rows[1], ["2026-12-01", "income", "salary", "3000000", "월급", ""])
        self.assertEqual(rows[2], ["2026-12-05", "expense", "food", "15000", "점심, 특식", "점심;외식"])
        self.assertEqual(len(rows), 3)  # 헤더 + 2행 (2027년 데이터 제외)

    def test_export_from_to_range(self) -> None:
        self.add_sample(date_value="2026-11-30", memo="밖1")
        self.add_sample(date_value="2026-12-01", memo="안1")
        self.add_sample(date_value="2026-12-31", memo="안2")
        self.add_sample(date_value="2027-01-01", memo="밖2")
        out = self.tmp_path / "range.csv"
        result = self.service.export_csv(out, from_date="2026-12-01", to_date="2026-12-31")
        self.assertEqual(result.count, 2)
        rows = list(csv.reader(io.StringIO(out.read_text(encoding="utf-8"))))
        self.assertEqual([row[4] for row in rows[1:]], ["안1", "안2"])
        # month 와 기간을 함께 주면 교집합
        out2 = self.tmp_path / "range2.csv"
        result2 = self.service.export_csv(out2, month="2026-12", from_date="2026-12-02", to_date="2026-12-31")
        self.assertEqual(result2.count, 1)

    def test_import_roundtrip_and_new_category(self) -> None:
        self.add_sample(date_value="2026-12-05", amount=15000, memo="점심, 특식", tags="점심,외식")
        out = self.tmp_path / "dec.csv"
        self.service.export_csv(out, month="2026-12")
        # 새 데이터 폴더로 가져오기 (기본 카테고리만 있음)
        other_dir = self.tmp_path / "other"
        other = BudgetService(other_dir)
        result = other.import_csv(out)
        self.assertEqual(result.imported, 1)
        self.assertEqual(result.skipped, 0)
        txs = other.search_transactions()
        self.assertEqual(len(txs), 1)
        self.assertEqual(txs[0].amount, 15000)
        self.assertEqual(txs[0].memo, "점심, 특식")
        self.assertEqual(txs[0].tags, ["점심", "외식"])
        self.assertEqual(txs[0].date, "2026-12-05")

        # CSV 에만 있는 카테고리는 자동 등록된다
        csv_path = self.tmp_path / "newcat.csv"
        csv_path.write_text(
            "date,type,category,amount,memo,tags\n"
            "2026-12-10,expense,hobby,25000,취미,;\n",
            encoding="utf-8",
        )
        result2 = other.import_csv(csv_path)
        self.assertEqual(result2.imported, 1)
        self.assertEqual(result2.new_categories, ["hobby"])
        self.assertIn("hobby", other.categories.list_names())

    def test_import_accepts_bom_and_option_file_path_forms(self) -> None:
        path = self.tmp_path / "bom.csv"
        path.write_text(
            "\ufeffdate,type,category,amount,memo,tags\n2026-12-01,expense,food,1000,BOM 파일,\n",
            encoding="utf-8",
        )
        result = self.service.import_csv(path)
        self.assertEqual(result.imported, 1)
        self.assertEqual(self.service.search_transactions()[0].memo, "BOM 파일")

    def test_import_skips_invalid_rows_and_reports(self) -> None:
        path = self.tmp_path / "mixed.csv"
        path.write_text(
            "date,type,category,amount,memo,tags\n"
            "2026-12-01,expense,food,1000,정상1,\n"
            "2026-13-01,expense,food,1000,날짜오류,\n"
            "2026-12-02,transfer,food,1000,유형오류,\n"
            "\n"
            "2026-12-03,expense,food,-5,금액오류,\n"
            "2026-12-04,income,salary,3000000,정상2,월급\n",
            encoding="utf-8",
        )
        result = self.service.import_csv(path)
        self.assertEqual(result.imported, 2)
        self.assertEqual(result.skipped, 3)
        self.assertEqual(len(result.errors), 3)
        self.assertIn("3행", result.errors[0])
        self.assertIn("날짜", result.errors[0])
        self.assertEqual(len(self.service.search_transactions()), 2)

    def test_import_all_invalid_or_header_only_raises(self) -> None:
        bad = self.tmp_path / "bad.csv"
        bad.write_text("date,type,category,amount,memo,tags\n2026-99-99,expense,food,1000,x,\n", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_csv(bad)
        self.assertIn("유효한 행이 없습니다", ctx.exception.message)

        empty = self.tmp_path / "empty.csv"
        empty.write_text("date,type,category,amount,memo,tags\n", encoding="utf-8")
        with self.assertRaises(ValidationError):
            self.service.import_csv(empty)

        blank = self.tmp_path / "blank.csv"
        blank.write_text("", encoding="utf-8")
        with self.assertRaises(ValidationError):
            self.service.import_csv(blank)

    def test_import_wrong_header_and_missing_file(self) -> None:
        wrong = self.tmp_path / "wrong.csv"
        wrong.write_text("date;type;category;amount\n2026-12-01;expense;food;1000\n", encoding="utf-8")
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_csv(wrong)
        self.assertIn("헤더", ctx.exception.message)
        with self.assertRaises(NotFoundError):
            self.service.import_csv(self.tmp_path / "missing.csv")
        with self.assertRaises(ValidationError):
            self.service.import_csv(self.tmp_path)  # 폴더

    def test_import_non_utf8_raises_validation_error(self) -> None:
        cp949 = self.tmp_path / "cp949.csv"
        cp949.write_bytes("date,type,category,amount,memo,tags\n2026-12-01,expense,food,1000,한글,\n".encode("cp949"))
        with self.assertRaises(ValidationError) as ctx:
            self.service.import_csv(cp949)
        self.assertIn("UTF-8", ctx.exception.message)

    def test_export_failure_cleans_tmp(self) -> None:
        self.add_sample()
        out = self.tmp_path / "fail.csv"
        with mock.patch("budget_app.storage.os.replace", side_effect=OSError(28, "No space")):
            with self.assertRaises(StorageError):
                self.service.export_csv(out, month="2026-12")
        self.assertFalse(out.exists())
        self.assertFalse(out.with_name(out.name + ".tmp").exists())

    def test_backup_creates_timestamped_zip_with_manifest(self) -> None:
        self.add_sample()
        self.service.set_budget("2026-12", 100000)
        self.service.add_recurring(type_value="expense", category="rent", amount=500000, day=25, memo="월세")
        archive = self.service.backup()
        self.assertTrue(archive.exists())
        self.assertEqual(archive.parent, self.data_dir / "backups")
        self.assertRegex(archive.name, r"^budget_backup_\d{8}-\d{6}(_\d+)?\.zip$")
        self.assertFalse(archive.with_name(archive.name + ".tmp").exists())
        with zipfile.ZipFile(archive) as zf:
            names = set(zf.namelist())
            self.assertIn("transactions.jsonl", names)
            self.assertIn("categories.jsonl", names)
            self.assertIn("budgets.jsonl", names)
            self.assertIn("recurring.jsonl", names)
            self.assertIn("manifest.json", names)
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            self.assertEqual(manifest["format"], "budget_app-backup-v1")
            self.assertTrue(manifest["files"])
            for entry in manifest["files"]:
                self.assertEqual(len(entry["sha256"]), 64)
                self.assertEqual(len(zf.read(entry["name"])), entry["bytes"])
            restored = zf.read("transactions.jsonl").decode("utf-8").strip()
            self.assertEqual(json.loads(restored)["id"], "TX-000001")
        # 백업 내용으로 실제 복원 가능
        restored_dir = self.tmp_path / "restored"
        restored_dir.mkdir()
        with zipfile.ZipFile(archive) as zf:
            for name in zf.namelist():
                if name.endswith(".jsonl") or name == "meta.json":
                    (restored_dir / name).write_bytes(zf.read(name))
        restored_service = BudgetService(restored_dir)
        self.assertEqual(restored_service.count_transactions(), 1)
        self.assertEqual(restored_service.get_budget("2026-12").amount, 100000)

    def test_backup_custom_out_dir_and_repeat(self) -> None:
        self.add_sample()
        out_dir = self.tmp_path / "my_backups"
        first = self.service.backup(out_dir)
        second = self.service.backup(out_dir)
        self.assertEqual(first.parent, out_dir)
        self.assertTrue(first.exists() and second.exists())
        self.assertNotEqual(first.name, second.name)


class ServiceRecurringTests(TempDirTestCase):
    def test_add_recurring_validation(self) -> None:
        rule = self.service.add_recurring(
            type_value="expense", category="rent", amount="500,000", day=25, memo="월세", tags="고정,주거"
        )
        self.assertEqual(rule.id, "RC-000001")
        self.assertEqual(rule.day, 25)
        self.assertEqual(rule.amount, 500000)
        self.assertEqual(rule.tags, ["고정", "주거"])
        self.assertTrue(rule.active)
        self.assertTrue((self.data_dir / "recurring.jsonl").exists())

        with self.assertRaises(ValidationError):
            self.service.add_recurring(type_value="expense", category="rent", amount=1, day=32)
        with self.assertRaises(ValidationError):
            self.service.add_recurring(type_value="expense", category="nope", amount=1, day=1)
        with self.assertRaises(ValidationError):
            self.service.add_recurring(type_value="x", category="rent", amount=1, day=1)
        with self.assertRaises(ValidationError):
            self.service.add_recurring(type_value="expense", category="rent", amount=0, day=1)
        self.assertEqual(len(self.service.list_recurring()), 1)

    def test_apply_recurring_creates_transactions_idempotently(self) -> None:
        rule = self.service.add_recurring(
            type_value="expense", category="rent", amount=500000, day=25, memo="월세", tags="고정"
        )
        self.service.add_recurring(type_value="income", category="salary", amount=3000000, day=1, memo="월급")
        result = self.service.apply_recurring("2026-12")
        self.assertEqual(result.month, "2026-12")
        self.assertEqual(result.created_count, 2)
        self.assertEqual(result.skipped, 0)
        self.assertEqual(result.total_rules, 2)
        txs = self.service.search_transactions()
        dates = sorted(tx.date for tx in txs)
        self.assertEqual(dates, ["2026-12-01", "2026-12-25"])
        rent_tx = self.service.search_transactions(query="월세")[0]
        self.assertEqual(rent_tx.category, "rent")
        self.assertEqual(rent_tx.amount, 500000)
        self.assertEqual(rent_tx.tags, ["고정"])

        again = self.service.apply_recurring("2026-12")
        self.assertEqual(again.created_count, 0)
        self.assertEqual(again.skipped, 2)
        self.assertEqual(self.service.count_transactions(), 2)
        self.assertEqual([r.id for r in self.service.list_recurring()], [rule.id, "RC-000002"])
        self.assertIn("2026-12", self.service.list_recurring()[0].applied_months)

        january = self.service.apply_recurring("2027-01")
        self.assertEqual(january.created_count, 2)
        self.assertEqual(self.service.count_transactions(), 4)

    def test_apply_recurring_clamps_day_to_month_end(self) -> None:
        self.service.add_recurring(type_value="expense", category="etc", amount=1000, day=31, memo="말일")
        self.service.apply_recurring("2026-02")
        self.service.apply_recurring("2028-02")  # 윤년
        self.service.apply_recurring("2026-04")
        dates = sorted(tx.date for tx in self.service.search_transactions())
        self.assertEqual(dates, ["2026-02-28", "2026-04-30", "2028-02-29"])

    def test_apply_recurring_without_rules_or_invalid_month(self) -> None:
        result = self.service.apply_recurring("2026-12")
        self.assertEqual(result.total_rules, 0)
        self.assertEqual(result.created_count, 0)
        with self.assertRaises(ValidationError):
            self.service.apply_recurring("2026-13")


# ===========================================================================
# 5. 데코레이터
# ===========================================================================
class DecoratorTests(TempDirTestCase):
    def test_handle_errors_budget_app_error(self) -> None:
        @handle_errors
        def boom() -> int:
            raise ValidationError("테스트 오류", hint="테스트 힌트")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = boom()
        self.assertEqual(code, 1)
        self.assertIn("[오류] 테스트 오류", stderr.getvalue())
        self.assertIn("[힌트] 테스트 힌트", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_handle_errors_uses_exception_exit_code(self) -> None:
        @handle_errors
        def boom() -> int:
            raise UsageError("사용법 오류")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(boom(), 2)
        self.assertIn("[오류] 사용법 오류", stderr.getvalue())
        self.assertIn("[힌트]", stderr.getvalue())

    def test_handle_errors_default_hint_when_exception_has_no_custom_hint(self) -> None:
        @handle_errors
        def boom() -> int:
            raise NotFoundError("없음")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(boom(), 1)
        self.assertIn("[힌트]", stderr.getvalue())

    def test_handle_errors_unexpected_exception_no_traceback(self) -> None:
        @handle_errors
        def boom() -> int:
            raise RuntimeError("kaboom")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = boom()
        self.assertEqual(code, 1)
        output = stderr.getvalue()
        self.assertIn("[오류] 예상치 못한 오류", output)
        self.assertIn("[힌트]", output)
        self.assertNotIn("Traceback", output)

    def test_handle_errors_keyboard_interrupt(self) -> None:
        @handle_errors
        def boom() -> int:
            raise KeyboardInterrupt

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(boom(), 130)
        self.assertIn("[오류] 사용자에 의해 작업이 중단되었습니다.", stderr.getvalue())

    def test_handle_errors_success_passthrough(self) -> None:
        @handle_errors
        def fine() -> int:
            return 0

        @handle_errors
        def none_returning():
            return None

        self.assertEqual(fine(), 0)
        self.assertEqual(none_returning(), 0)

    def test_log_execution_logs_entry_and_exit(self) -> None:
        @log_execution
        def add(a: int, b: int) -> int:
            return a + b

        with self.assertLogs("budget_app", level="INFO") as captured:
            self.assertEqual(add(1, 2), 3)
        joined = "\n".join(captured.output)
        self.assertIn("add(1, 2)", joined)
        self.assertIn("반환: 3", joined)

    def test_log_execution_logs_exception_and_reraises(self) -> None:
        @log_execution
        def explode() -> None:
            raise ValueError("x")

        with self.assertLogs("budget_app", level="INFO") as captured:
            with self.assertRaises(ValueError):
                explode()
        self.assertIn("실패", "\n".join(captured.output))

    def test_measure_time_records_elapsed_and_logs(self) -> None:
        @measure_time
        def work() -> str:
            return "done"

        with self.assertLogs("budget_app", level="DEBUG") as captured:
            self.assertEqual(work(), "done")
        self.assertIn("실행 시간", "\n".join(captured.output))
        self.assertGreaterEqual(work.last_elapsed_ms, 0.0)
        self.assertIsInstance(work.last_elapsed_ms, float)

    def test_decorators_preserve_metadata(self) -> None:
        @handle_errors
        @log_execution
        def documented() -> int:
            """문서화된 함수."""
            return 0

        self.assertEqual(documented.__name__, "documented")
        self.assertEqual(documented.__doc__, "문서화된 함수.")

    def test_service_methods_are_instrumented(self) -> None:
        self.assertTrue(hasattr(BudgetService.add_transaction, "last_elapsed_ms"))
        with self.assertLogs("budget_app", level="INFO") as captured:
            self.service.add_transaction("2026-12-01", "expense", "food", 1000, "점심", "")
        joined = "\n".join(captured.output)
        self.assertIn("BudgetService.add_transaction", joined)
        self.assertGreaterEqual(BudgetService.add_transaction.last_elapsed_ms, 0.0)


# ===========================================================================
# 6. 포맷터
# ===========================================================================
class FormatterTests(unittest.TestCase):
    def test_display_width_handles_wide_and_combining_chars(self) -> None:
        self.assertEqual(display_width("abc"), 3)
        self.assertEqual(display_width("한글"), 4)
        self.assertEqual(display_width("가a"), 3)
        self.assertEqual(display_width("e\u0301"), 1)  # 결합 문자는 폭 0
        self.assertEqual(display_width(""), 0)

    def test_pad_alignments(self) -> None:
        self.assertEqual(pad("한", 6, "left"), "한    ")
        self.assertEqual(pad("한", 6, "right"), "    한")
        self.assertEqual(pad("한", 5, "center"), " 한  ")
        self.assertEqual(display_width(pad("금액", 10, "right")), 10)
        self.assertEqual(pad("abcdef", 3), "abcdef")  # 폭보다 길면 그대로

    def test_truncate(self) -> None:
        self.assertEqual(truncate("hello", 10), "hello")
        self.assertEqual(truncate("hello world", 6), "hello…")
        self.assertEqual(display_width(truncate("한글테스트입니다", 7)), 7)
        self.assertEqual(truncate("abc", 0), "")

    def test_format_won(self) -> None:
        self.assertEqual(format_won(0), "0원")
        self.assertEqual(format_won(1234567), "1,234,567원")
        self.assertEqual(format_won(-5000), "-5,000원")

    def test_render_bar(self) -> None:
        self.assertEqual(render_bar(0), "[░░░░░░░░░░]")
        self.assertEqual(render_bar(50), "[█████░░░░░]")
        self.assertEqual(render_bar(100), "[██████████]")
        self.assertEqual(render_bar(350), "[██████████]")

    def test_render_table_aligns_korean_cells(self) -> None:
        table = render_table(
            ("ID", "메모", "금액"),
            [("TX-000001", "점심 김치찌개", "12,000원"), ("TX-000002", "버스", "1,500원")],
            ("left", "left", "right"),
        )
        lines = table.splitlines()
        widths = {display_width(line) for line in lines}
        self.assertEqual(len(widths), 1, f"모든 줄의 표시 폭이 같아야 함: {lines}")
        self.assertIn("점심 김치찌개", table)
        # 금액 열은 오른쪽 정렬 (짧은 값 앞에 공백)
        self.assertIn("│ 12,000원 │", lines[3])
        self.assertIn("│  1,500원 │", lines[4])

    def test_render_transactions_and_summary(self) -> None:
        tx = Transaction(id="TX-000001", date="2026-12-01", type="expense", category="food", amount=12000, memo="점심", tags=["점심"])
        rendered = render_transactions([tx])
        self.assertIn("TX-000001", rendered)
        self.assertIn("지출", rendered)
        self.assertIn("#점심", rendered)
        self.assertEqual(render_transactions([]), "(표시할 내역이 없습니다)")

        empty_summary = Summary(month="2026-11", transaction_count=0, total_income=0, total_expense=0, balance=0)
        self.assertIn("데이터 없음", render_summary(empty_summary))

        summary = Summary(
            month="2026-12",
            transaction_count=2,
            total_income=100000,
            total_expense=60000,
            balance=40000,
            budget=Budget(month="2026-12", amount=100000),
            top_expenses=[("food", 60000, 2)],
        )
        text = render_summary(summary)
        self.assertIn("총수입", text)
        self.assertIn("100,000원", text)
        self.assertIn("60.0%", text)
        self.assertIn("남은 예산", text)
        self.assertNotIn("[경고]", text)
        self.assertIn("지출 TOP 1", text)
        self.assertIn("food", text)
        self.assertIn("100.0%)", text)  # 지출 TOP 비중

    def test_render_tables_for_budgets_categories_recurring(self) -> None:
        self.assertIn("없습니다", render_budgets([]))
        self.assertIn("없습니다", render_categories([]))
        self.assertIn("없습니다", render_recurring([]))
        budgets = [Budget(month="2026-12", amount=500000, updated_at="2026-12-19T19:00:00")]
        self.assertIn("500,000원", render_budgets(budgets))
        categories = [Category(name="food", created_at="2026-12-19T19:00:00")]
        self.assertIn("food", render_categories(categories, {"food": 3}))
        self.assertIn("3건", render_categories(categories, {"food": 3}))
        rules = [RecurringRule(id="RC-000001", type="expense", category="rent", amount=500000, day=25, memo="월세", applied_months=["2026-12"])]
        rendered_rules = render_recurring(rules)
        self.assertIn("RC-000001", rendered_rules)
        self.assertIn("매월 25일", rendered_rules)
        self.assertIn("2026-12", rendered_rules)


# ===========================================================================
# 7. CLI (in-process)
# ===========================================================================
class CliInProcessTests(TempDirTestCase):
    def run_cli(self, argv: list[str], inputs: list[str] | None = None):
        stdout, stderr = io.StringIO(), io.StringIO()
        if inputs is None:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = main(argv)
        else:
            with mock.patch("builtins.input", side_effect=inputs):
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_add_interactive_and_list(self) -> None:
        code, out, err = self.run_cli(
            ["add", "-data-dir", str(self.data_dir)],
            ["2026-12-01", "expense", "food", "12000", "점심", "점심,외식"],
        )
        self.assertEqual(code, 0, err)
        self.assertIn("[저장 완료] id=TX-000001", out)
        self.assertIn("12,000원", out)
        code, out, err = self.run_cli(["list", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn("TX-000001", out)
        self.assertIn("총 1건 중 최신 1건", out)

    def test_add_uses_defaults_for_empty_date_and_type(self) -> None:
        code, out, err = self.run_cli(
            ["add", "--data-dir", str(self.data_dir)],
            ["", "", "food", "5000", "", ""],
        )
        self.assertEqual(code, 0, err)
        txs = BudgetService(self.data_dir).search_transactions()
        self.assertEqual(len(txs), 1)
        self.assertEqual(txs[0].type, "expense")
        self.assertEqual(txs[0].amount, 5000)
        self.assertEqual(txs[0].tags, [])

    def test_add_reprompts_on_invalid_input(self) -> None:
        code, out, err = self.run_cli(
            ["add", "-data-dir", str(self.data_dir)],
            ["2026-13-99", "2026-12-02", "expense", "nope", "food", "-5", "1000", "메모", ""],
        )
        self.assertEqual(code, 0, err)
        self.assertIn("날짜 형식이 올바르지 않습니다", out)
        self.assertIn("등록되지 않은 카테고리입니다: nope", out)
        self.assertIn("1원 이상의 양수", out)
        self.assertIn("[저장 완료] id=TX-000001", out)

    def test_add_eof_cancels_with_exit_code_130(self) -> None:
        code, out, err = self.run_cli(["add", "-data-dir", str(self.data_dir)], EOFError())
        self.assertEqual(code, 130)
        self.assertIn("[오류] 입력이 끝나", err)
        self.assertIn("[힌트]", err)
        self.assertEqual(BudgetService(self.data_dir).count_transactions(), 0)

    def test_list_empty_and_limit_and_double_dash(self) -> None:
        code, out, err = self.run_cli(["list", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn("등록된 내역이 없습니다", out)
        for day in (1, 2, 3):
            self.add_sample(date_value=f"2026-12-0{day}", memo=f"내역{day}")
        code, out, err = self.run_cli(["list", "--limit", "2", "--data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn("총 3건 중 최신 2건", out)
        self.assertIn("내역3", out)
        self.assertNotIn("내역1", out)
        code, out, err = self.run_cli(["list", "-limit", "0", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("[오류]", err)
        self.assertIn("[힌트]", err)

    def test_global_data_dir_before_command(self) -> None:
        self.add_sample()
        code, out, err = self.run_cli(["-data-dir", str(self.data_dir), "list"])
        self.assertEqual(code, 0, err)
        self.assertIn("TX-000001", out)
        code, out, err = self.run_cli(["--data-dir", str(self.data_dir), "summary", "--month", "2026-12"])
        self.assertEqual(code, 0, err)
        self.assertIn("2026-12 요약", out)

    def test_search_cli(self) -> None:
        self.add_sample(date_value="2026-12-01", memo="점심 김치찌개", tags="점심,한식")
        self.add_sample(date_value="2026-12-02", category="transport", amount=1500, memo="버스", tags="출근")
        code, out, err = self.run_cli(
            ["search", "-from", "2026-12-01", "-to", "2026-12-31", "-category", "food", "-type", "expense", "-q", "김치", "-tag", "한식", "-data-dir", str(self.data_dir)]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("검색 결과 1건", out)
        self.assertIn("김치찌개", out)
        self.assertNotIn("버스", out)
        code, out, err = self.run_cli(["search", "--q", "없는단어", "--data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn("조건에 맞는 내역이 없습니다", out)
        code, out, err = self.run_cli(["search", "-from", "2026-12-31", "-to", "2026-12-01", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("시작일", err)

    def test_summary_cli_with_budget_and_over(self) -> None:
        self.add_sample(date_value="2026-12-01", category="food", amount=120000)
        self.add_sample(date_value="2026-12-02", type_value="income", category="salary", amount=50000)
        code, out, err = self.run_cli(["budget", "set", "-month", "2026-12", "-amount", "100000", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("[예산 저장 완료] 2026-12 예산 100,000원", out)
        code, out, err = self.run_cli(["budget", "show", "--month", "2026-12", "--data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("100,000원", out)
        code, out, err = self.run_cli(["summary", "-month", "2026-12", "-top", "1", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("총수입", out)
        self.assertIn("120,000원", out)
        self.assertIn("-70,000원", out)
        self.assertIn("120.0%", out)
        self.assertIn("[경고] 예산 초과!", out)
        self.assertIn("20,000원 초과", out)
        self.assertIn("지출 TOP 1", out)
        code, out, err = self.run_cli(["summary", "-month", "2026-11", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn("데이터 없음", out)
        code, out, err = self.run_cli(["budget", "show", "-month", "2026-11", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("[오류]", err)
        self.assertIn("[힌트]", err)
        code, out, err = self.run_cli(["budget", "list", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn("2026-12", out)

    def test_category_cli_flow(self) -> None:
        code, out, err = self.run_cli(["category", "list", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        for name in DEFAULT_CATEGORIES:
            self.assertIn(name, out)
        code, out, err = self.run_cli(["category", "add", "cafe", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("[카테고리 추가 완료] cafe", out)
        code, out, err = self.run_cli(["category", "add", "cafe", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("이미 등록된 카테고리", err)
        self.add_sample(category="cafe", amount=4500)
        code, out, err = self.run_cli(["category", "remove", "cafe", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("[오류]", err)
        self.assertIn("-replace", err)
        code, out, err = self.run_cli(["category", "remove", "cafe", "--replace", "etc", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("대체한 뒤 삭제", out)
        self.assertEqual(self.service.search_transactions()[0].category, "etc")

    def test_update_and_delete_cli(self) -> None:
        tx = self.add_sample()
        code, out, err = self.run_cli(["update", "-id", tx.id, "-amount", "9900", "-memo", "수정됨", "-tags", "a,b", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("[수정 완료] id=TX-000001", out)
        self.assertIn("9,900원", out)
        self.assertIn("#a #b", out)
        code, out, err = self.run_cli(["update", "--id", "1", "--date", "2026-12-07", "--type", "income", "--category", "etc", "--data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.service.search_transactions()[0].date, "2026-12-07")
        code, out, err = self.run_cli(["update", "-id", "TX-000001", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("수정할 항목", err)
        code, out, err = self.run_cli(["update", "-id", "TX-999999", "-memo", "x", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("찾을 수 없습니다", err)
        code, out, err = self.run_cli(["delete", "-id", "TX-000001", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("[삭제 완료] id=TX-000001", out)
        code, out, err = self.run_cli(["delete", "-id", "TX-000001", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("[오류]", err)
        self.assertIn("[힌트]", err)

    def test_export_import_cli(self) -> None:
        self.add_sample(date_value="2026-12-01", amount=12000, memo="점심")
        out_csv = str(self.tmp_path / "export.csv")
        code, out, err = self.run_cli(["export", "-month", "2026-12", "-out", out_csv, "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("[내보내기 완료] 1건", out)
        self.assertTrue(Path(out_csv).exists())
        # 다른 data-dir 로 import
        other_dir = self.tmp_path / "imported"
        code, out, err = self.run_cli(["import", out_csv, "-data-dir", str(other_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("[가져오기 완료] 1건 등록 (건너뜀 0건)", out)
        # -file 옵션 형태
        other_dir2 = self.tmp_path / "imported2"
        code, out, err = self.run_cli(["import", "-file", out_csv, "-data-dir", str(other_dir2)])
        self.assertEqual(code, 0, err)
        self.assertIn("1건 등록", out)
        code, out, err = self.run_cli(["import", "-data-dir", str(other_dir2)])
        self.assertNotEqual(code, 0)
        self.assertIn("CSV 파일 경로", err)
        code, out, err = self.run_cli(["export", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("범위", err)
        code, out, err = self.run_cli(["import", str(self.tmp_path / "missing.csv"), "-data-dir", str(other_dir2)])
        self.assertNotEqual(code, 0)
        self.assertIn("찾을 수 없습니다", err)

    def test_import_cli_reports_skipped_rows(self) -> None:
        path = self.tmp_path / "mixed.csv"
        path.write_text(
            "date,type,category,amount,memo,tags\n"
            "2026-12-01,expense,food,1000,정상,\n"
            "2026-99-01,expense,food,1000,오류,\n",
            encoding="utf-8",
        )
        code, out, err = self.run_cli(["import", str(path), "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("1건 등록 (건너뜀 1건)", out)
        self.assertIn("[경고] 3행", out)

    def test_backup_and_recurring_cli(self) -> None:
        self.add_sample()
        code, out, err = self.run_cli(["backup", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("[백업 완료]", out)
        self.assertIn("budget_backup_", out)
        code, out, err = self.run_cli(["backup", "--out", str(self.tmp_path / "bk"), "--data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn(str(self.tmp_path / "bk"), out)

        code, out, err = self.run_cli(
            ["recurring", "add", "-type", "expense", "-category", "rent", "-amount", "500000", "-day", "25", "-memo", "월세", "-data-dir", str(self.data_dir)]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("[반복내역 등록 완료] id=RC-000001", out)
        code, out, err = self.run_cli(["recurring", "list", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("RC-000001", out)
        self.assertIn("매월 25일", out)
        code, out, err = self.run_cli(["recurring", "apply", "-month", "2026-12", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("1건 생성", out)
        code, out, err = self.run_cli(["recurring", "apply", "-month", "2026-12", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("새로 생성된 내역이 없습니다", out)
        code, out, err = self.run_cli(["recurring", "add", "-type", "expense", "-category", "rent", "-amount", "1", "-day", "40", "-data-dir", str(self.data_dir)])
        self.assertNotEqual(code, 0)
        self.assertIn("1~31", err)

    def test_recurring_apply_without_rules(self) -> None:
        code, out, err = self.run_cli(["recurring", "apply", "-month", "2026-12", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn("등록된 반복 내역이 없습니다", out)
        code, out, err = self.run_cli(["recurring", "list", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        self.assertIn("총 0개", out)

    def test_help_and_usage_errors(self) -> None:
        for argv in (["-help"], ["--help"], ["-h"], ["list", "-help"], ["budget", "-help"], ["recurring", "-help"]):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(argv)
                self.assertEqual(code, 0)
                self.assertIn("usage:", out)
        code, out, err = self.run_cli([])
        self.assertEqual(code, 2)
        self.assertIn("usage:", out)
        self.assertIn("[오류] 명령이 지정되지 않았습니다.", err)
        self.assertIn("[힌트]", err)

        code, out, err = self.run_cli(["bogus"])
        self.assertEqual(code, 2)
        self.assertIn("[오류]", err)
        self.assertIn("[힌트]", err)
        self.assertNotIn("Traceback", out + err)

        code, out, err = self.run_cli(["list", "-limit", "abc", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 2)
        self.assertIn("invalid int value", err)

        code, out, err = self.run_cli(["budget", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 2)
        self.assertIn("[오류]", err)

        code, out, err = self.run_cli(["update", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 2)
        self.assertIn("-id", err)

        code, out, err = self.run_cli(["budget", "set", "-month", "2026-12", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 2)
        self.assertIn("amount", err)

    def test_default_data_dir_is_relative_current_directory(self) -> None:
        cwd = os.getcwd()
        target = self.tmp_path / "cwd_test"
        target.mkdir()
        try:
            os.chdir(target)
            code, out, err = self.run_cli(["list"])
            self.assertEqual(code, 0)
            self.assertIn("등록된 내역이 없습니다", out)
            self.assertTrue((target / "data" / "categories.jsonl").exists())
            code, out, err = self.run_cli(["add"], ["2026-12-01", "expense", "food", "1000", "점심", ""])
            self.assertEqual(code, 0, err)
            self.assertTrue((target / "data" / "transactions.jsonl").exists())
        finally:
            os.chdir(cwd)

    def test_log_file_written_in_data_dir(self) -> None:
        self.add_sample()
        code, out, err = self.run_cli(["list", "-data-dir", str(self.data_dir)])
        self.assertEqual(code, 0)
        log_file = self.data_dir / "logs" / "app.log"
        self.assertTrue(log_file.exists())
        text = log_file.read_text(encoding="utf-8")
        self.assertIn("명령 실행: list", text)
        self.assertIn("BudgetService.list_transactions", text)

    def test_parser_exposes_single_and_double_dash_aliases(self) -> None:
        parser = build_parser()
        text = parser.format_help()
        self.assertIn("-help", text)
        self.assertIn("--data-dir", text)
        for command in ("add", "list", "search", "summary", "budget", "category", "update", "delete", "export", "import", "backup", "recurring"):
            self.assertIn(command, text)
        # 단일 대시와 이중 대시 옵션이 모두 등록돼 있는지 확인
        argv = ["search", "-from", "2026-12-01", "-to", "2026-12-31", "-category", "food", "-type", "expense", "-q", "x", "-tag", "y", "-limit", "5", "-data-dir", str(self.data_dir)]
        args = parser.parse_args(argv)
        self.assertEqual((args.command, args.from_date, args.to_date, args.category, args.type, args.q, args.tag, args.limit), ("search", "2026-12-01", "2026-12-31", "food", "expense", "x", "y", 5))
        args2 = parser.parse_args(["search", "--from", "2026-12-01", "--to", "2026-12-31", "--category", "food", "--type", "expense", "--q", "x", "--tag", "y", "--limit", "5", "--data-dir", str(self.data_dir)])
        self.assertEqual(vars(args), vars(args2))


# ===========================================================================
# 8. 실제 서브프로세스 CLI 실행
# ===========================================================================
class CliSubprocessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.data_dir = self.tmp_path / "data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_module(self, args: list[str], stdin_text: str | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONPATH"] = str(PROJECT_ROOT)
        return subprocess.run(
            [sys.executable, "-m", "budget_app", *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=str(PROJECT_ROOT),
            env=env,
            timeout=60,
        )

    def test_add_list_summary_end_to_end(self) -> None:
        proc = self.run_module(
            ["add", "-data-dir", str(self.data_dir)],
            "2026-12-01\nexpense\nfood\n12000\n점심 김치찌개\n점심,외식\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[저장 완료] id=TX-000001", proc.stdout)
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)

        proc = self.run_module(
            ["add", "--data-dir", str(self.data_dir)],
            "2026-12-05\nincome\nsalary\n3000000\n월급\n\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[저장 완료] id=TX-000002", proc.stdout)

        proc = self.run_module(["list", "-limit", "1", "-data-dir", str(self.data_dir)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("TX-000002", proc.stdout)
        self.assertNotIn("TX-000001", proc.stdout)
        self.assertIn("총 2건 중 최신 1건", proc.stdout)

        proc = self.run_module(["budget", "set", "-month", "2026-12", "-amount", "10000", "-data-dir", str(self.data_dir)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.run_module(["summary", "-month", "2026-12", "-top", "3", "-data-dir", str(self.data_dir)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("2,988,000원", proc.stdout)  # 잔액
        self.assertIn("[경고] 예산 초과!", proc.stdout)
        self.assertIn("2,000원 초과", proc.stdout)

        # 저장 파일 3종이 실제로 존재
        for name in ("transactions.jsonl", "categories.jsonl", "budgets.jsonl"):
            self.assertTrue((self.data_dir / name).exists(), name)

    def test_help_exit_zero(self) -> None:
        proc = self.run_module(["-help"])
        self.assertEqual(proc.returncode, 0)
        self.assertIn("usage:", proc.stdout)
        self.assertIn("add", proc.stdout)
        self.assertIn("--data-dir", proc.stdout)

    def test_errors_exit_nonzero_without_traceback(self) -> None:
        scenarios = [
            ["list", "-data-dir", str(self.data_dir), "-limit", "0"],
            ["delete", "-id", "TX-999999", "-data-dir", str(self.data_dir)],
            ["update", "-id", "TX-999999", "-memo", "x", "-data-dir", str(self.data_dir)],
            ["export", "-data-dir", str(self.data_dir)],
            ["budget", "show", "-month", "2026-12", "-data-dir", str(self.data_dir)],
            ["category", "remove", "nope", "-data-dir", str(self.data_dir)],
            ["import", str(self.tmp_path / "missing.csv"), "-data-dir", str(self.data_dir)],
            ["bogus"],
            ["list", "-limit", "abc"],
            ["search", "-from", "2026-13-01", "-data-dir", str(self.data_dir)],
        ]
        for args in scenarios:
            with self.subTest(args=args):
                proc = self.run_module(args)
                self.assertNotEqual(proc.returncode, 0)
                combined = proc.stdout + proc.stderr
                self.assertIn("[오류]", proc.stderr)
                self.assertIn("[힌트]", proc.stderr)
                self.assertNotIn("Traceback", combined)

    def test_add_eof_exit_130(self) -> None:
        proc = self.run_module(["add", "-data-dir", str(self.data_dir)], "")
        self.assertEqual(proc.returncode, 130)
        self.assertIn("[오류]", proc.stderr)
        self.assertNotIn("Traceback", proc.stdout + proc.stderr)

    def test_export_import_backup_recurring_subprocess(self) -> None:
        self.run_module(["add", "-data-dir", str(self.data_dir)], "2026-12-01\nexpense\nfood\n12000\n점심\n점심,외식\n")
        out_csv = self.tmp_path / "dec.csv"
        proc = self.run_module(["export", "-month", "2026-12", "-out", str(out_csv), "-data-dir", str(self.data_dir)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(out_csv.exists())
        self.assertEqual(out_csv.read_text(encoding="utf-8").splitlines()[0], "date,type,category,amount,memo,tags")

        other = self.tmp_path / "other"
        proc = self.run_module(["import", str(out_csv), "-data-dir", str(other)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1건 등록", proc.stdout)

        proc = self.run_module(["backup", "-data-dir", str(self.data_dir)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[백업 완료]", proc.stdout)

        proc = self.run_module(["recurring", "add", "-type", "expense", "-category", "rent", "-amount", "500000", "-day", "25", "-data-dir", str(self.data_dir)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.run_module(["recurring", "apply", "-month", "2026-12", "-data-dir", str(self.data_dir)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("1건 생성", proc.stdout)
        proc = self.run_module(["list", "-data-dir", str(self.data_dir)])
        self.assertIn("TX-000002", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
