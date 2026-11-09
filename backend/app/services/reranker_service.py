"""
BGE CrossEncoder 重排服务。

优先使用 Apple Silicon 的 MPS。
如果 MPS 不可用或推理失败，自动切换到 CPU。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sentence_transformers import CrossEncoder

from app.core.config import settings
from app.services.token_windows import make_rerank_pairs

logger = logging.getLogger(__name__)


class RerankerBusy(TimeoutError):
    """Bounded admission rejected the request; no native inference was started."""

    def __init__(self, message: str, *, code: str = 'queue_full') -> None:
        super().__init__(message)
        self.code = code


class RerankerService:
    """BGE CrossEncoder 文本重排服务。"""

    def __init__(self) -> None:
        self.model: CrossEncoder | None = None
        self.device: str | None = None
        self._load_lock = asyncio.Lock()
        self._load_task: asyncio.Task | None = None
        self._inference_task: asyncio.Task | None = None
        self._waiters: deque[asyncio.Future] = deque()
        self._active = False
        self._idle = asyncio.Event()
        self._idle.set()
        self._closing = False

    async def _acquire_slot(self) -> None:
        if self._closing:
            raise RerankerBusy('重排服务正在关闭，请稍后重试', code='closing')
        if not self._active:
            self._active = True
            self._idle.clear()
            return
        # Finished/cancelled waiters need not count against admission while
        # their caller is waiting for its finally block to run.
        self._waiters = deque(waiter for waiter in self._waiters if not waiter.done())
        if len(self._waiters) >= settings.RERANKER_MAX_WAITERS:
            logger.warning('BGE 等待队列已满：waiting=%s', len(self._waiters))
            raise RerankerBusy('重排请求较多，等待队列已满，请稍后重试')
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        started = time.monotonic()
        try:
            try:
                async with asyncio.timeout(settings.RERANKER_QUEUE_TIMEOUT):
                    await waiter
            except RerankerBusy:
                raise
            except TimeoutError as exc:
                logger.warning('BGE 排队超时：wait_ms=%.0f', (time.monotonic() - started) * 1000)
                raise RerankerBusy('等待重排超时，请稍后重试', code='queue_timeout') from exc
            logger.info('BGE 排队完成：wait_ms=%.0f', (time.monotonic() - started) * 1000)
        except BaseException:
            # A slot may have been handed over immediately before cancellation.
            # Return that reservation or every later request would remain stuck.
            if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                self._release_slot()
            raise
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)

    def _release_slot(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return
        self._active = False
        self._idle.set()

    def choose_device(self) -> str:
        """选择推理设备，优先使用 MPS。"""
        import torch

        configured = settings.RERANKER_DEVICE

        if configured == "cpu":
            return "cpu"

        if configured == "mps":
            if torch.backends.mps.is_available():
                return "mps"

            logger.warning(
                "配置要求使用 MPS，但当前环境不可用，改用 CPU"
            )
            return "cpu"

        if torch.backends.mps.is_available():
            return "mps"

        return "cpu"

    async def load(self) -> None:
        """Share lazy initialization even if a caller times out or disconnects."""
        if self.model is not None:
            return
        async with self._load_lock:
            if self.model is not None:
                return
            if self._load_task is None or self._load_task.done():
                self._load_task = asyncio.create_task(self._load_once())
                self._load_task.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
            pending = self._load_task
        # Cancelling an await cannot stop PyTorch's loading thread. Keep that
        # single initialization alive so another caller cannot allocate a copy.
        await asyncio.shield(pending)

    async def _load_once(self) -> None:
        device = self.choose_device()

        try:
            self.model = await asyncio.to_thread(
                self._load_model,
                device,
            )
            self.device = device

            logger.info(
                "BGE Reranker 加载完成，设备：%s",
                device,
            )
        except Exception:
            if device != "mps":
                raise

            logger.warning(
                "MPS 加载 BGE Reranker 失败，改用 CPU",
                exc_info=True,
            )

            self.model = await asyncio.to_thread(
                self._load_model,
                "cpu",
            )
            self.device = "cpu"

            logger.info(
                "BGE Reranker 已切换到 CPU"
            )

    async def warm_up(self) -> dict:
        """Exercise serving batch sizes and near-limit inputs before traffic."""
        started = time.monotonic()
        if settings.RERANKER_PROVIDER == 'qwen':
            results = await self.rerank(query='什么是 RAG', results=[{'content': 'RAG 是检索增强生成'}], top_k=1)
            return {'device': 'llama.cpp', 'dtype': 'Q8_0', 'duration_ms': (time.monotonic() - started) * 1000,
                    'score': results[0]['score']}
        await self.load()
        query = '如何准备 AI 开发实习'
        tokenizer = self.model.tokenizer
        special = tokenizer.num_special_tokens_to_add(pair=True)
        query_ids = tokenizer.encode(query, add_special_tokens=False, verbose=False)
        query_ids = query_ids[:min(96, (settings.RERANKER_MAX_LENGTH - special) // 3)]
        budget = settings.RERANKER_MAX_LENGTH - len(query_ids) - special - 4
        seed = tokenizer.encode('项目目标、资料来源、实现流程、验证方法与岗位要求。',
                                add_special_tokens=False, verbose=False)
        content = tokenizer.decode((seed * ((budget + len(seed) - 1) // len(seed)))[:budget],
                                   skip_special_tokens=True)
        # A single tiny pair did not prepare the batch/length used in serving.
        # Batch+1 also exercises the final single-item batch, without embedding
        # calls, user files or extra copies of the model.
        count = min(settings.RERANKER_BATCH_SIZE, 8) + 1
        results = await self.rerank(
            query=query,
            results=[{'content': content, 'score': 1.0} for _ in range(count)],
            top_k=1,
            enabled=True,
        )
        if not results or not math.isfinite(results[0]['rerank_score']) or self.model is None:
            raise RuntimeError('BGE 预热推理没有返回有效评分')
        return {'device': self.device, 'dtype': str(self.model.model.dtype),
                'duration_ms': round((time.monotonic() - started) * 1000),
                'warmup_candidates': count, 'max_length': settings.RERANKER_MAX_LENGTH}


    @staticmethod
    def _load_model(
            device: str,
    ) -> CrossEncoder:
        """同步加载模型。"""
        import torch
        from sentence_transformers import CrossEncoder

        # Keep the CPU fallback in FP32; load half weights directly on MPS
        # rather than first allocating an FP32 model on the GPU.
        dtype = torch.float16 if device == 'mps' and settings.RERANKER_DTYPE == 'float16' else torch.float32
        logger.info('加载 BGE：device=%s dtype=%s', device, dtype)
        model = CrossEncoder(
            settings.RERANKER_MODEL,
            device=device,
            max_length=settings.RERANKER_MAX_LENGTH,
            model_kwargs={'torch_dtype': dtype},
        )
        if model.model.dtype != dtype:
            raise RuntimeError('BGE 实际加载精度与配置不一致')
        logger.info('BGE 参数已加载：device=%s dtype=%s', device, model.model.dtype)
        return model

    async def rerank(
            self,
            *,
            query: str,
            results: list[dict[str, Any]],
            top_k: int,
            enabled: bool | None = None,
    ) -> list[dict[str, Any]]:
        """对 RRF 结果进行 BGE 重排。"""

        if not results:
            return []

        rerank_enabled = settings.RERANKER_ENABLED if enabled is None else enabled
        if not rerank_enabled:
            return results[:top_k]

        # Admission precedes lazy loading, so cold-start waiters are bounded too.
        await self._acquire_slot()
        handed_off = False
        try:
            if settings.RERANKER_PROVIDER == 'qwen':
                from app.services.local_models import rerank_qwen
                # Remote native computation may outlive a disconnected HTTP caller.
                async def local_inference():
                    try:
                        return await rerank_qwen(query, results, top_k)
                    finally:
                        self._release_slot()
                task = asyncio.create_task(local_inference())
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                handed_off = True
                return await asyncio.shield(task)
            await self.load()
            if self._closing:
                raise RerankerBusy('重排服务正在关闭，请稍后重试', code='closing')
            task = asyncio.create_task(self._run_inference(query, results, top_k))
            self._inference_task = task

            def finished(pending):
                if self._inference_task is pending:
                    self._inference_task = None
                if not pending.cancelled():
                    pending.exception()

            task.add_done_callback(finished)
            handed_off = True
            # Request cancellation cannot stop native PyTorch/MPS. The producer
            # retains the slot until the actual computation and cleanup finish.
            return await asyncio.shield(task)
        finally:
            if not handed_off:
                self._release_slot()

    async def _run_inference(self, query, results, top_k):
        started = time.monotonic()
        try:
            return await self._predict_with_fallback(query, results, top_k)
        finally:
            # Return unused Metal buffers after each forward. Weights remain
            # loaded, but cached intermediate allocations need not occupy the
            # unified memory of an 8GB Mac between requests.
            if self.device == 'mps':
                import torch
                try:
                    torch.mps.empty_cache()
                except Exception as exc:
                    logger.debug('MPS 推理缓存清理失败（%s）', type(exc).__name__)
            logger.info('BGE 本轮计算结束：device=%s，用时 %.1f 秒', self.device, time.monotonic() - started)
            self._release_slot()

    async def _predict_with_fallback(self, query, results, top_k):

        try:
            return await asyncio.to_thread(
                self._rerank_sync,
                query,
                results,
                top_k,
            )
        except Exception:
            if self.device != "mps":
                raise

            logger.warning(
                "MPS 执行 BGE Reranker 失败，改用 CPU",
                exc_info=True,
            )

            await self.switch_to_cpu()

            return await asyncio.to_thread(
                self._rerank_sync,
                query,
                results,
                top_k,
            )

    def _rerank_sync(
            self,
            query: str,
            results: list[dict[str, Any]],
            top_k: int,
    ) -> list[dict[str, Any]]:
        """同步执行 CrossEncoder 预测。"""

        if self.model is None:
            raise RuntimeError(
                "BGE Reranker 尚未加载"
            )

        pairs, owners = make_rerank_pairs(
            self.model.tokenizer, query,
            [str(result.get("content", "")) for result in results],
            settings.RERANKER_MAX_LENGTH,
        )
        logger.info("重排候选=%s，token窗口=%s", len(results), len(pairs))

        scores = self.model.predict(
            pairs,
            batch_size=settings.RERANKER_BATCH_SIZE,
            show_progress_bar=False,
        )

        # A relevant tail window must not be lost to head-only truncation.
        aggregated = [float("-inf")] * len(results)
        for owner, score in zip(owners, scores, strict=True):
            if not math.isfinite(float(score)):
                raise RuntimeError('BGE 重排返回非有限评分')
            aggregated[owner] = max(aggregated[owner], float(score))
        reranked: list[dict[str, Any]] = []

        for result, score in zip(
                results,
                aggregated,
                strict=True,
        ):
            item = dict(result)

            # 保留 RRF 分数，最终 score 改为 BGE 重排分。
            item["rrf_score"] = float(
                result.get(
                    "rrf_score",
                    result.get("score", 0.0),
                )
            )
            item["rerank_score"] = float(score)
            item["score"] = float(score)
            item["source"] = "hybrid_reranked"

            reranked.append(item)

        reranked.sort(
            key=lambda item: item["rerank_score"],
            reverse=True,
        )

        return reranked[:top_k]

    async def switch_to_cpu(self) -> None:
        """释放当前模型并切换到 CPU。"""
        import torch

        old_device = self.device
        self.model = None
        self.device = None

        if old_device == 'mps':
            try:
                torch.mps.empty_cache()
            except Exception as exc:
                logger.debug("MPS 缓存清理失败（%s）", type(exc).__name__)

        async with self._load_lock:
            if self.model is None:
                self.model = await asyncio.to_thread(
                    self._load_model,
                    "cpu",
                )
                self.device = "cpu"

    async def close(self) -> None:
        """释放模型。"""
        self._closing = True
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_exception(RerankerBusy('重排服务正在关闭，请稍后重试', code='closing'))
        # Do not clear weights under a running forward, or abandon a native
        # loading thread that could repopulate self.model after shutdown.
        await self._idle.wait()
        self._inference_task = None
        if self._load_task is not None and not self._load_task.done():
            try:
                await asyncio.shield(self._load_task)
            except Exception as exc:
                logger.debug('关闭时 BGE 加载失败（%s）', type(exc).__name__)
        self._load_task = None
        old_device = self.device
        self.model = None
        self.device = None

        if old_device == 'mps':
            import torch
            try:
                torch.mps.empty_cache()
            except Exception as exc:
                logger.debug("MPS 缓存清理失败（%s）", type(exc).__name__)


reranker_service = RerankerService()
