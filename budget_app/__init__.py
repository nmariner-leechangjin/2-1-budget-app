"""용돈기입장 CLI 패키지 (Python 3.10+ 표준 라이브러리 전용).

계층 구조::

    cli.py        →  service.py  →  storage.py  →  models.py
       │                │
       └ decorators.py ─┘   formatter.py / errors.py

실행::

    python -m budget_app -help
    python -m budget_app add
    python -m budget_app list -limit 10
"""
from __future__ import annotations

from .cli import main
from .errors import (
    BudgetAppError,
    CategoryInUseError,
    NotFoundError,
    StorageError,
    UsageError,
    ValidationError,
)
from .models import Budget, Category, RecurringRule, Summary, Transaction
from .service import BudgetService
from .storage import BudgetStore, CategoryStore, RecurringStore, TransactionRepository

__version__ = "1.0.0"

__all__ = [
    "__version__",
    "main",
    "BudgetService",
    "Transaction",
    "Category",
    "Budget",
    "RecurringRule",
    "Summary",
    "TransactionRepository",
    "CategoryStore",
    "BudgetStore",
    "RecurringStore",
    "BudgetAppError",
    "ValidationError",
    "UsageError",
    "NotFoundError",
    "CategoryInUseError",
    "StorageError",
]
