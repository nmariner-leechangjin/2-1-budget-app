"""저장소 계층(JSONL + 원자적 교체).

설계 원칙
---------
1. **제너레이터 스트리밍 읽기** — :func:`iter_jsonl` 이 파일을 한 줄씩 읽어 ``yield`` 하므로
   파일 전체를 메모리에 올리지 않는다. 상위 서비스도 이 제너레이터를 그대로 소비한다.
2. **원자적 쓰기** — :func:`atomic_write_text` 가 같은 폴더의 ``<파일명>.tmp`` 에 먼저 쓰고
   ``flush`` + ``os.fsync`` 후 ``os.replace`` 로 교체한다. 같은 파일 시스템에서의
   ``os.replace`` 는 POSIX 기준 원자적이므로, 쓰는 도중 프로그램이 죽어도 기존 파일은 온전하다.
3. **손상 내성** — 읽는 도중 JSON 파싱에 실패한 줄은 경고 로그를 남기고 건너뛴다.
   나머지 정상 레코드는 그대로 사용할 수 있다.

저장 파일(기본 폴더 ``./data``)
--------------------------------
* ``transactions.jsonl``  내역        — :class:`TransactionRepository`
* ``categories.jsonl``    카테고리    — :class:`CategoryStore`
* ``budgets.jsonl``       월 예산     — :class:`BudgetStore`
* ``recurring.jsonl``     반복 내역   — :class:`RecurringStore`
* ``meta.json``           ID 시퀀스   — :class:`MetaStore`
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence, TextIO

from .errors import NotFoundError, StorageError
from .models import (
    DEFAULT_CATEGORIES,
    Budget,
    Category,
    RecurringRule,
    Transaction,
)

logger = logging.getLogger("budget_app")


def _now_iso() -> str:
    """현재 시각을 초 단위 ISO-8601 문자열로 반환."""
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# JSONL 공통 유틸 (제너레이터 스트리밍 + 원자적 쓰기)
# ---------------------------------------------------------------------------
def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    """JSONL 파일을 한 줄씩 읽어 dict 로 ``yield`` 하는 제너레이터.

    파일이 없으면 빈 이터레이터처럼 동작한다(예외 없음).
    JSON 파싱에 실패하거나 dict 가 아닌 줄은 경고를 남기고 건너뛴다.
    """
    if not path.exists():
        return
    try:
        with path.open("r", encoding="utf-8") as fp:
            for line_no, line in enumerate(fp, start=1):
                text = line.strip()
                if not text:
                    continue
                try:
                    record = json.loads(text)
                except json.JSONDecodeError:
                    logger.warning("%s %d번째 줄이 손상되어 건너뜁니다.", path.name, line_no)
                    continue
                if isinstance(record, dict):
                    yield record
                else:
                    logger.warning("%s %d번째 줄이 객체(dict)가 아니어서 건너뜁니다.", path.name, line_no)
    except OSError as exc:
        raise StorageError(
            f"{path.name} 파일을 읽을 수 없습니다: {exc.strerror or exc}",
            hint="파일 권한과 경로를 확인하세요.",
        ) from exc
    except UnicodeDecodeError as exc:
        raise StorageError(
            f"{path.name} 파일이 UTF-8 인코딩이 아닙니다.",
            hint="파일이 손상되지 않았는지 확인하고, 필요하면 backup 폴더의 백업으로 복원하세요.",
        ) from exc


def atomic_write_text(path: Path, write_fn: Callable[[TextIO], None]) -> None:
    """``<path>.tmp`` 에 쓴 뒤 ``os.replace`` 로 원자적 교체한다.

    ``write_fn`` 이 예외를 던지거나 디스크 쓰기에 실패하면 임시 파일을 지우고
    기존 파일을 그대로 둔 채 :class:`StorageError` (또는 원래 예외)를 다시 던진다.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fp:
            write_fn(fp)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise StorageError(
            f"{path.name} 파일을 저장하지 못했습니다: {exc.strerror or exc}",
            hint="디스크 공간과 폴더 쓰기 권한을 확인한 뒤 다시 시도하세요.",
        ) from exc
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def write_jsonl(path: Path, records: Iterable[dict[str, Any]]) -> None:
    """레코드 이터러블을 JSONL 로 원자적 저장한다. (한 줄 = 한 레코드, UTF-8, ensure_ascii=False)"""

    def _write(fp: TextIO) -> None:
        for record in records:
            fp.write(json.dumps(record, ensure_ascii=False) + "\n")

    atomic_write_text(path, _write)


# ---------------------------------------------------------------------------
# ID 시퀀스 (meta.json)
# ---------------------------------------------------------------------------
class MetaStore:
    """다음 ID 를 만들기 위한 단조 증가 시퀀스 저장소."""

    FILE_NAME = "meta.json"

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)

    @property
    def path(self) -> Path:
        return self.data_dir / self.FILE_NAME

    def _load(self) -> dict[str, int]:
        if not self.path.exists():
            return {}
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw) if raw.strip() else {}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("%s 파일을 읽지 못해 시퀀스를 0부터 다시 계산합니다: %s", self.FILE_NAME, exc)
            return {}
        if not isinstance(data, dict):
            return {}
        result: dict[str, int] = {}
        for key, value in data.items():
            if isinstance(value, int) and not isinstance(value, bool):
                result[str(key)] = value
        return result

    def get(self, key: str) -> int:
        return self._load().get(key, 0)

    def bump(self, key: str, floor: int = 0) -> int:
        """``key`` 시퀀스를 ``max(현재값, floor) + 1`` 로 올리고 새 값을 반환."""
        data = self._load()
        new_value = max(data.get(key, 0), floor) + 1
        data[key] = new_value

        def _write(fp: TextIO) -> None:
            fp.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")

        atomic_write_text(self.path, _write)
        return new_value


# ---------------------------------------------------------------------------
# 내역 저장소
# ---------------------------------------------------------------------------
class TransactionRepository:
    """``transactions.jsonl`` 저장소. 읽기는 제너레이터, 쓰기는 원자적 전체 교체."""

    FILE_NAME = "transactions.jsonl"
    ID_PREFIX = "TX"
    SEQ_KEY = "last_transaction_seq"

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.meta = MetaStore(self.data_dir)

    @property
    def path(self) -> Path:
        return self.data_dir / self.FILE_NAME

    # ---- 읽기 (제너레이터 스트리밍) -------------------------------------
    def iter_all(self) -> Iterator[Transaction]:
        """파일을 한 줄씩 읽어 :class:`Transaction` 을 ``yield`` 한다."""
        for record in iter_jsonl(self.path):
            try:
                yield Transaction.from_dict(record)
            except (KeyError, TypeError, ValueError):
                logger.warning("%s: 형식이 올바르지 않은 내역 레코드를 건너뜁니다.", self.FILE_NAME)

    def load_all(self) -> list[Transaction]:
        """전체 내역 리스트(수정·삭제 등 전체 재작성이 필요한 경우에만 사용)."""
        return list(self.iter_all())

    def count(self) -> int:
        """스트리밍으로 건수만 센다."""
        return sum(1 for _ in self.iter_all())

    def max_seq(self) -> int:
        """저장된 내역 ID 중 가장 큰 숫자 부분."""
        top = 0
        for tx in self.iter_all():
            seq_part = tx.id.rpartition("-")[2]
            if seq_part.isdigit():
                top = max(top, int(seq_part))
        return top

    def next_id(self) -> str:
        """다음 내역 ID(``TX-000001``)를 발급하고 시퀀스를 저장한다."""
        seq = self.meta.bump(self.SEQ_KEY, floor=self.max_seq())
        return f"{self.ID_PREFIX}-{seq:06d}"

    # ---- 쓰기 (원자적 교체) ---------------------------------------------
    def save_all(self, transactions: Iterable[Transaction]) -> None:
        """전체 목록을 임시 파일에 쓰고 원자적으로 교체한다."""
        write_jsonl(self.path, (tx.to_dict() for tx in transactions))

    def add(self, tx: Transaction) -> Transaction:
        existing = self.load_all()
        existing.append(tx)
        self.save_all(existing)
        return tx

    def add_many(self, txs: Sequence[Transaction]) -> int:
        if not txs:
            return 0
        existing = self.load_all()
        existing.extend(txs)
        self.save_all(existing)
        return len(txs)

    def find(self, tx_id: str) -> Transaction | None:
        for tx in self.iter_all():
            if tx.id == tx_id:
                return tx
        return None

    def update(self, tx: Transaction) -> Transaction:
        txs = self.load_all()
        for index, current in enumerate(txs):
            if current.id == tx.id:
                txs[index] = tx
                self.save_all(txs)
                return tx
        raise NotFoundError(
            f"해당 ID의 내역을 찾을 수 없습니다: {tx.id}",
            hint="`list` 명령으로 등록된 ID를 확인하세요.",
        )

    def delete(self, tx_id: str) -> Transaction:
        txs = self.load_all()
        for index, current in enumerate(txs):
            if current.id == tx_id:
                removed = txs.pop(index)
                self.save_all(txs)
                return removed
        raise NotFoundError(
            f"해당 ID의 내역을 찾을 수 없습니다: {tx_id}",
            hint="`list` 명령으로 등록된 ID를 확인하세요.",
        )


# ---------------------------------------------------------------------------
# 카테고리 저장소
# ---------------------------------------------------------------------------
class CategoryStore:
    """``categories.jsonl`` 저장소."""

    FILE_NAME = "categories.jsonl"

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)

    @property
    def path(self) -> Path:
        return self.data_dir / self.FILE_NAME

    def iter_all(self) -> Iterator[Category]:
        for record in iter_jsonl(self.path):
            try:
                yield Category.from_dict(record)
            except (KeyError, TypeError, ValueError):
                logger.warning("%s: 형식이 올바르지 않은 카테고리 레코드를 건너뜁니다.", self.FILE_NAME)

    def load_all(self) -> list[Category]:
        return list(self.iter_all())

    def list_names(self) -> list[str]:
        return [category.name for category in self.iter_all()]

    def exists(self, name: str) -> bool:
        return any(category.name == name for category in self.iter_all())

    def save_all(self, categories: Iterable[Category]) -> None:
        write_jsonl(self.path, (category.to_dict() for category in categories))

    def ensure_defaults(self, defaults: Sequence[str] = DEFAULT_CATEGORIES) -> list[Category]:
        """파일이 아직 없을 때만 기본 카테고리를 생성한다(안 A).

        이미 파일이 있으면(사용자가 기본 카테고리를 지운 경우 포함) 다시 만들지 않는다.
        """
        if self.path.exists():
            return []
        created = [Category(name=name, created_at=_now_iso()) for name in defaults]
        self.save_all(created)
        return created

    def add(self, category: Category) -> Category:
        categories = self.load_all()
        categories.append(category)
        self.save_all(categories)
        return category

    def add_many(self, new_categories: Sequence[Category]) -> int:
        if not new_categories:
            return 0
        categories = self.load_all()
        categories.extend(new_categories)
        self.save_all(categories)
        return len(new_categories)

    def remove(self, name: str) -> bool:
        categories = self.load_all()
        remaining = [category for category in categories if category.name != name]
        if len(remaining) == len(categories):
            return False
        self.save_all(remaining)
        return True


# ---------------------------------------------------------------------------
# 월 예산 저장소
# ---------------------------------------------------------------------------
class BudgetStore:
    """``budgets.jsonl`` 저장소. 한 달에 한 건만 유지한다."""

    FILE_NAME = "budgets.jsonl"

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)

    @property
    def path(self) -> Path:
        return self.data_dir / self.FILE_NAME

    def iter_all(self) -> Iterator[Budget]:
        for record in iter_jsonl(self.path):
            try:
                yield Budget.from_dict(record)
            except (KeyError, TypeError, ValueError):
                logger.warning("%s: 형식이 올바르지 않은 예산 레코드를 건너뜁니다.", self.FILE_NAME)

    def list_all(self) -> list[Budget]:
        return sorted(self.iter_all(), key=lambda budget: budget.month)

    def get(self, month: str) -> Budget | None:
        for budget in self.iter_all():
            if budget.month == month:
                return budget
        return None

    def save_all(self, budgets: Iterable[Budget]) -> None:
        write_jsonl(self.path, (budget.to_dict() for budget in budgets))

    def set(self, budget: Budget) -> Budget:
        budgets = [b for b in self.iter_all() if b.month != budget.month]
        budgets.append(budget)
        budgets.sort(key=lambda b: b.month)
        self.save_all(budgets)
        return budget


# ---------------------------------------------------------------------------
# 반복 내역 저장소
# ---------------------------------------------------------------------------
class RecurringStore:
    """``recurring.jsonl`` 저장소."""

    FILE_NAME = "recurring.jsonl"
    ID_PREFIX = "RC"
    SEQ_KEY = "last_recurring_seq"

    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.meta = MetaStore(self.data_dir)

    @property
    def path(self) -> Path:
        return self.data_dir / self.FILE_NAME

    def iter_all(self) -> Iterator[RecurringRule]:
        for record in iter_jsonl(self.path):
            try:
                yield RecurringRule.from_dict(record)
            except (KeyError, TypeError, ValueError):
                logger.warning("%s: 형식이 올바르지 않은 반복 내역 레코드를 건너뜁니다.", self.FILE_NAME)

    def load_all(self) -> list[RecurringRule]:
        return list(self.iter_all())

    def has_rules(self) -> bool:
        return any(True for _ in self.iter_all())

    def save_all(self, rules: Iterable[RecurringRule]) -> None:
        write_jsonl(self.path, (rule.to_dict() for rule in rules))

    def max_seq(self) -> int:
        top = 0
        for rule in self.iter_all():
            seq_part = rule.id.rpartition("-")[2]
            if seq_part.isdigit():
                top = max(top, int(seq_part))
        return top

    def next_id(self) -> str:
        seq = self.meta.bump(self.SEQ_KEY, floor=self.max_seq())
        return f"{self.ID_PREFIX}-{seq:06d}"

    def add(self, rule: RecurringRule) -> RecurringRule:
        rules = self.load_all()
        rules.append(rule)
        self.save_all(rules)
        return rule
