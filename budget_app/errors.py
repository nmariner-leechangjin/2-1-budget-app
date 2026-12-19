"""애플리케이션 예외 계층.

모든 도메인 예외는 :class:`BudgetAppError` 를 상속하며 ``message`` 와 ``hint`` 를
함께 가진다. CLI 의 ``@handle_errors`` 데코레이터는 이 예외를 잡아

    [오류] message
    [힌트] hint

형식으로만 출력하고 절대 Traceback 을 노출하지 않는다.

``exit_code`` 로 오류의 성격에 맞는 종료 코드를 구분한다.

* ``1``  : 일반 오류(검증 실패, 대상 없음, 저장소 오류, 카테고리 사용 중)
* ``2``  : CLI 사용법 오류(알 수 없는 옵션/명령, 잘못된 인자 형식)
* ``130``: 사용자가 Ctrl+C 또는 입력 종료(EOF)로 작업을 취소
"""
from __future__ import annotations

__all__ = [
    "BudgetAppError",
    "ValidationError",
    "UsageError",
    "NotFoundError",
    "CategoryInUseError",
    "StorageError",
    "OperationCancelled",
]


class BudgetAppError(Exception):
    """모든 도메인 예외의 최상위 클래스."""

    default_hint: str = "입력값을 확인한 뒤 다시 시도하세요. 전체 도움말: python -m budget_app -help"
    exit_code: int = 1

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint if hint is not None else self.default_hint


class ValidationError(BudgetAppError):
    """입력값 검증 실패 (날짜·금액·유형·카테고리·태그 형식 등)."""

    default_hint = "입력 형식을 확인한 뒤 다시 시도하세요. 전체 도움말: python -m budget_app -help"
    exit_code = 1


class UsageError(ValidationError):
    """CLI 인자/명령 사용법 오류. argparse 의 ``error()`` 도 이 예외를 던진다."""

    default_hint = "`python -m budget_app -help` 로 전체 도움말을 확인하세요."
    exit_code = 2


class NotFoundError(BudgetAppError):
    """요청한 ID·카테고리·예산·파일이 존재하지 않을 때."""

    default_hint = "`list` 명령으로 등록된 내역과 ID를 확인하세요."
    exit_code = 1


class CategoryInUseError(BudgetAppError):
    """사용 중인 카테고리를 대체 카테고리 없이 삭제하려 할 때."""

    default_hint = "`category remove <이름> -replace <대체 카테고리>` 로 대체하거나, 내역의 카테고리를 먼저 바꾸세요."
    exit_code = 1


class StorageError(BudgetAppError):
    """파일 읽기/쓰기 실패 (권한, 디스크 공간, 손상된 인코딩 등)."""

    default_hint = "data 폴더의 권한과 디스크 공간을 확인하고, 필요하면 `backup` 폴더의 백업을 복원하세요."
    exit_code = 1


class OperationCancelled(BudgetAppError):
    """대화형 입력 도중 EOF 또는 Ctrl+C 로 취소한 경우."""

    default_hint = "명령을 다시 실행해 주세요."
    exit_code = 130
