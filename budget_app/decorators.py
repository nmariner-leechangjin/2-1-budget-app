"""공통 관심사(cross-cutting concern) 데코레이터.

* :func:`handle_errors`  - 예외를 ``[오류]/[힌트]`` 메시지와 종료 코드로 변환
* :func:`log_execution`  - 함수 호출/반환/예외를 로그로 남김
* :func:`measure_time`   - 실행 시간을 측정해 로그와 함수 속성에 기록

세 데코레이터 모두 ``functools.wraps`` 로 원본 함수의 메타데이터를 보존하므로
디버깅·문서화 도구에서 함수 이름과 docstring 이 그대로 보인다.
"""
from __future__ import annotations

import functools
import logging
import sys
import time
from typing import Any, Callable, TypeVar

from .errors import BudgetAppError

logger = logging.getLogger("budget_app")
# 라이브러리 기본 관례: 핸들러가 설정되지 않아도 logging.lastResort 로 인한
# 불필요한 stderr 출력(특히 Traceback)이 나지 않도록 NullHandler 를 붙인다.
if not any(isinstance(handler, logging.NullHandler) for handler in logger.handlers):
    logger.addHandler(logging.NullHandler())

F = TypeVar("F", bound=Callable[..., Any])

_PRIMITIVE_TYPES = (str, int, float, bool, type(None), tuple, list, dict, set)


def _short_repr(value: Any, limit: int = 60) -> str:
    """로그 한 줄이 길어지지 않도록 값을 축약해 표현한다."""
    try:
        text = repr(value)
    except Exception:  # noqa: BLE001 - 로그용 표현 실패는 무시
        text = f"<{type(value).__name__}>"
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text


def _format_call_args(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    # 첫 인자가 self/cls(도메인 객체)면 로그에서 생략한다.
    visible = args
    if args and not isinstance(args[0], _PRIMITIVE_TYPES):
        visible = args[1:]
    parts = [_short_repr(a) for a in visible]
    parts.extend(f"{k}={_short_repr(v)}" for k, v in kwargs.items())
    return ", ".join(parts)


def handle_errors(func: F) -> F:
    """CLI 핸들러용 최상위 예외 처리 데코레이터.

    * :class:`BudgetAppError` → ``[오류] message`` + ``[힌트] hint`` → ``exc.exit_code``
    * ``KeyboardInterrupt``    → ``[오류] 중단됨`` → ``130``
    * 그 밖의 모든 ``Exception`` → Traceback 없이 ``[오류]`` + ``[힌트]`` → ``1``

    오류 메시지는 표준 오류(stderr)로 출력한다.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> int:
        try:
            result = func(*args, **kwargs)
        except BudgetAppError as exc:
            print(f"[오류] {exc.message}", file=sys.stderr)
            if exc.hint:
                print(f"[힌트] {exc.hint}", file=sys.stderr)
            return exc.exit_code
        except KeyboardInterrupt:
            print("[오류] 사용자에 의해 작업이 중단되었습니다.", file=sys.stderr)
            print(
                "[힌트] 저장 중이던 내용은 임시 파일(.tmp)만 남기고 원본 데이터는 그대로 유지됩니다. 다시 실행하세요.",
                file=sys.stderr,
            )
            return 130
        except BrokenPipeError:
            # 예: `list | head` 처럼 파이프가 먼저 닫힌 경우는 조용히 정상 종료
            return 0
        except Exception as exc:  # noqa: BLE001 - 최후의 안전망: Traceback 금지
            logger.exception("예상치 못한 오류가 %s 에서 발생했습니다.", func.__qualname__)
            print(
                f"[오류] 예상치 못한 오류가 발생했습니다: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            print(
                "[힌트] 명령 형식을 확인하거나, 문제가 계속되면 data 폴더의 파일과 backup 폴더의 백업을 확인하세요.",
                file=sys.stderr,
            )
            return 1
        return result if isinstance(result, int) else 0

    return wrapper  # type: ignore[return-value]


def log_execution(func: F) -> F:
    """함수 호출 시작/정상 반환/예외 발생을 로거(``budget_app``)에 기록한다."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        call_args = _format_call_args(args, kwargs)
        logger.info("→ %s(%s)", func.__qualname__, call_args)
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            logger.info("✗ %s 실패: %s: %s", func.__qualname__, type(exc).__name__, exc)
            raise
        logger.info("← %s 반환: %s", func.__qualname__, _short_repr(result))
        return result

    return wrapper  # type: ignore[return-value]


def measure_time(func: F) -> F:
    """함수 실행 시간을 측정한다.

    측정값은 ``DEBUG`` 로그로 남기고, 래퍼 함수의 ``last_elapsed_ms`` 속성에
    최근 측정값(밀리초)을 저장해 테스트나 벤치마크에서 바로 꺼내 볼 수 있다.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        try:
            return func(*args, **kwargs)
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            wrapper.last_elapsed_ms = elapsed_ms  # type: ignore[attr-defined]
            logger.debug("⏱ %s 실행 시간: %.3fms", func.__qualname__, elapsed_ms)

    wrapper.last_elapsed_ms = 0.0  # type: ignore[attr-defined]
    return wrapper  # type: ignore[return-value]
