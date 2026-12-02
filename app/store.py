"""线程安全的内存存储：物理页台账、版本号、试算计划生命周期与启动回收。"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .planner import Move, PageRequest, PageState, PlanResult, plan_batch

PLAN_PENDING = "pending"
PLAN_CONFIRMED = "confirmed"
PLAN_REJECTED = "rejected"          # 确认时发现页已变动
PLAN_CANCELLED = "cancelled"
PLAN_SUPERSEDED = "superseded"      # 被更新的试算计划顶替
PLAN_EXPIRED = "expired"            # 到期后存在未成功上报的虚拟机，预留被回收

# 启动上报各台虚拟机的状态码
BOOT_STARTED = "started"            # 已在到期前成功上报
BOOT_PENDING = "pending"            # 尚未上报且未到期
BOOT_RECLAIMED = "reclaimed"        # 未上报，到期后整段已回收


class StoreError(Exception):
    """业务校验失败（API 层映射为 4xx）。"""


class NotFoundError(StoreError):
    """计划或虚拟机不存在（API 层映射为 404）。"""


class LateReportError(StoreError):
    """首次启动上报晚于到期时刻（API 层映射为 409）。"""


@dataclass
class Page:
    pfn: int
    owner: Optional[str] = None
    movable: bool = True
    reserved: bool = False

    def snapshot(self) -> dict:
        return {
            "pfn": self.pfn,
            "owner": self.owner,
            "movable": self.movable,
            "reserved": self.reserved,
        }


@dataclass
class PlanRecord:
    plan_id: str
    status: str
    result: PlanResult
    version: int                       # 试算时的状态版本
    page_snapshots: Dict[int, dict]    # 计划依赖页的快照
    move_budget: int
    requests: List[dict]
    detail: Optional[dict] = None      # 确认/驳回后的结果说明
    # 启动期限相关：wait_seconds 为 None 表示确认时未填期限，照旧无到期回收
    wait_seconds: Optional[int] = None
    confirmed_at: Optional[float] = None
    deadline_at: Optional[float] = None
    deadline_swept: bool = False       # 到期处理是否已执行过（幂等）
    # vm_id -> {"reported_at": 时间戳, "retry_count": 重试次数}
    boot_reports: Dict[str, dict] = field(default_factory=dict)


class PageStore:
    def __init__(self, clock: Optional[Callable[[], float]] = None) -> None:
        self._lock = threading.RLock()
        self._pages: Dict[int, Page] = {}
        self._version: int = 0
        self._plans: Dict[str, PlanRecord] = {}
        self._pending_id: Optional[str] = None
        # 可注入时钟，便于测试在不真实等待的情况下模拟到期
        self._clock = clock or time.time

    def set_clock(self, clock: Callable[[], float]) -> None:
        """替换时钟来源（主要给测试用，须在持有锁的方法内调用）。"""
        self._clock = clock

    # ---------- 内部工具 ----------
    def _bump(self) -> None:
        self._version += 1

    def _get(self, pfn: int) -> Page:
        if pfn not in self._pages:
            raise StoreError(f"页 {pfn} 不存在")
        return self._pages[pfn]

    def _snapshot_touched(self, pfns: List[int]) -> Dict[int, dict]:
        return {p: self._get(p).snapshot() for p in pfns}

    def _plan_view(self, record: PlanRecord) -> dict:
        r = record.result
        now = self._clock()
        boot_status = []
        for vm_id, start, size in r.satisfied:
            report = record.boot_reports.get(vm_id)
            if report is not None:
                state = BOOT_STARTED
            elif record.deadline_at is not None and (
                record.deadline_swept or now >= record.deadline_at
            ):
                state = BOOT_RECLAIMED
            else:
                state = BOOT_PENDING
            boot_status.append(
                {
                    "vm_id": vm_id,
                    "start_pfn": start,
                    "size": size,
                    "state": state,
                    "reported_at": None if report is None else report["reported_at"],
                    "retry_count": 0 if report is None else report["retry_count"],
                }
            )
        return {
            "plan_id": record.plan_id,
            "status": record.status,
            "state_version": record.version,
            "current_version": self._version,
            "move_budget": record.move_budget,
            "satisfied": [
                {"vm_id": vm_id, "start_pfn": start, "size": size}
                for vm_id, start, size in r.satisfied
            ],
            "moves": [
                {"pfn": m.pfn, "owner": m.owner, "destination": m.destination}
                for m in r.moves
            ],
            "total_moves": r.total_moves,
            "unsatisfied": [
                {"vm_id": vm_id, "reason": reason}
                for vm_id, reason in r.unsatisfied
            ],
            "startup": {
                "wait_seconds": record.wait_seconds,
                "confirmed_at": record.confirmed_at,
                "deadline_at": record.deadline_at,
                "deadline_swept": record.deadline_swept,
                "deadline_due": (
                    record.deadline_at is not None and now >= record.deadline_at
                ),
                "boot_status": boot_status,
            },
            "detail": record.detail,
        }

    # ---------- 到期懒回收 ----------
    def _sweep_due_plans(self) -> None:
        """处理所有已到期但尚未处理的有期限计划（调用方须已持有锁）。

        规则：
        * 只回收“未成功上报”的虚拟机所占整段预留页，已上报的预留继续有效；
        * 回收只把仍处于 reserved 且归属该虚拟机的页置为空闲，已经被重新
          分配（普通申请等）的页不会被动到；
        * 确认时搬走的普通页留在目的地，本方法完全不触碰它们；
        * 幂等：deadline_swept 标记保证每个计划只回收一次。
        """
        now = self._clock()
        for record in self._plans.values():
            if record.status != PLAN_CONFIRMED or record.deadline_swept:
                continue
            if record.deadline_at is None or now < record.deadline_at:
                continue
            record.deadline_swept = True
            reported = set(record.boot_reports)
            reclaimed: List[dict] = []
            for vm_id, start, size in record.result.satisfied:
                if vm_id in reported:
                    continue  # 已成功上报，预留继续有效
                span = list(range(start, start + size))
                freed_pfns: List[int] = []
                for pfn in span:
                    page = self._get(pfn)
                    # 只回收仍归该虚拟机所有的预留页；已重新分配的页保持现状
                    if page.reserved and page.owner == vm_id:
                        page.owner = None
                        page.reserved = False
                        page.movable = True
                        freed_pfns.append(pfn)
                reclaimed.append(
                    {"vm_id": vm_id, "start_pfn": start, "size": size,
                     "freed_pfns": freed_pfns}
                )
            if reclaimed:
                record.status = PLAN_EXPIRED
                self._bump()
                record.detail = {
                    **(record.detail or {}),
                    "reclaim": {
                        "swept_at": now,
                        "deadline_at": record.deadline_at,
                        "reclaimed_vms": reclaimed,
                    },
                }
            else:
                # 全部虚拟机都按期上报：无需回收，计划保持 confirmed
                record.detail = {
                    **(record.detail or {}),
                    "deadline": {
                        "swept_at": now,
                        "deadline_at": record.deadline_at,
                        "message": "全部虚拟机已按期启动上报，预留继续有效",
                    },
                }

    # ---------- 台账初始化 ----------
    def reset_pages(self, pages: List[dict]) -> dict:
        with self._lock:
            pfns = [p["pfn"] for p in pages]
            if len(pfns) != len(set(pfns)):
                raise StoreError("物理页 pfn 存在重复")
            if any(p < 0 for p in pfns):
                raise StoreError("pfn 不能为负数")
            self._pages = {
                p["pfn"]: Page(
                    pfn=p["pfn"],
                    owner=p.get("owner"),
                    movable=bool(p.get("movable", True)),
                    reserved=bool(p.get("reserved", False)),
                )
                for p in pages
            }
            # 旧计划全部失效
            for old in self._plans.values():
                if old.status == PLAN_PENDING:
                    old.status = PLAN_SUPERSEDED
            self._plans.clear()
            self._pending_id = None
            self._bump()
            return {"state_version": self._version, "pages": len(self._pages)}

    def state_view(self) -> dict:
        with self._lock:
            # 台账查询本身就是回收触发点：查询先执行到期回收
            self._sweep_due_plans()
            return {
                "state_version": self._version,
                "pages": [self._pages[p].snapshot() for p in sorted(self._pages)],
                "pending_plan_id": self._pending_id,
            }

    # ---------- 普通页申请 / 释放（试算期间照常工作） ----------
    def allocate(self, owner: str, pfn: int, movable: bool = True) -> dict:
        with self._lock:
            self._sweep_due_plans()
            page = self._get(pfn)
            if page.reserved:
                raise StoreError(f"页 {pfn} 已被大页预留，不能普通申请")
            if page.owner is not None:
                raise StoreError(f"页 {pfn} 已被 {page.owner} 占用")
            page.owner = owner
            page.movable = movable
            self._bump()
            return page.snapshot()

    def free(self, pfn: int) -> dict:
        with self._lock:
            self._sweep_due_plans()
            page = self._get(pfn)
            if page.reserved:
                raise StoreError(f"页 {pfn} 是预留页，不能普通释放")
            if page.owner is None:
                raise StoreError(f"页 {pfn} 本来就是空闲页")
            page.owner = None
            self._bump()
            return page.snapshot()

    # ---------- 批量试算 ----------
    def create_plan(self, requests: List[dict], move_budget: int) -> dict:
        with self._lock:
            # 大页试算同样是回收触发点：先用回收后的台账再试算
            self._sweep_due_plans()
            if not self._pages:
                raise StoreError("物理页台账为空，请先录入物理页")
            vm_ids = [r["vm_id"] for r in requests]
            if len(vm_ids) != len(set(vm_ids)):
                raise StoreError("同一批次中 vm_id 不能重复")

            planner_pages = {
                pfn: PageState(
                    pfn=p.pfn, owner=p.owner, movable=p.movable, reserved=p.reserved
                )
                for pfn, p in self._pages.items()
            }
            page_requests = [
                PageRequest(vm_id=r["vm_id"], size=r["size"]) for r in requests
            ]
            result = plan_batch(planner_pages, page_requests, move_budget)

            plan_id = uuid.uuid4().hex[:12]
            if self._pending_id and self._pending_id in self._plans:
                self._plans[self._pending_id].status = PLAN_SUPERSEDED
            record = PlanRecord(
                plan_id=plan_id,
                status=PLAN_PENDING,
                result=result,
                version=self._version,
                page_snapshots=self._snapshot_touched(result.touch_pfns),
                move_budget=move_budget,
                requests=list(requests),
            )
            self._plans[plan_id] = record
            self._pending_id = plan_id
            return self._plan_view(record)

    def get_plan(self, plan_id: str) -> dict:
        with self._lock:
            record = self._plans.get(plan_id)
            if record is None:
                raise StoreError(f"计划 {plan_id} 不存在")
            return self._plan_view(record)

    def list_plans(self) -> List[dict]:
        with self._lock:
            return [self._plan_view(self._plans[i]) for i in sorted(self._plans)]

    def cancel_plan(self, plan_id: str) -> dict:
        with self._lock:
            record = self._plans.get(plan_id)
            if record is None:
                raise StoreError(f"计划 {plan_id} 不存在")
            if record.status != PLAN_PENDING:
                raise StoreError(f"计划当前状态为 {record.status}，不能取消")
            record.status = PLAN_CANCELLED
            if self._pending_id == plan_id:
                self._pending_id = None
            return self._plan_view(record)

    # ---------- 确认：冲突检测 + 一次性搬页与预留 ----------
    def confirm_plan(
        self, plan_id: str, wait_seconds: Optional[int] = None
    ) -> dict:
        with self._lock:
            self._sweep_due_plans()
            record = self._plans.get(plan_id)
            if record is None:
                raise StoreError(f"计划 {plan_id} 不存在")
            if record.status != PLAN_PENDING:
                raise StoreError(f"计划当前状态为 {record.status}，不能确认")

            # 冲突检测：计划依赖的任何一页属性发生变化即整批退回
            conflicts = []
            for pfn, snap in record.page_snapshots.items():
                current = self._get(pfn)
                if current.snapshot() != snap:
                    conflicts.append(
                        {
                            "pfn": pfn,
                            "snapshot_at_plan": snap,
                            "current": current.snapshot(),
                        }
                    )
            if conflicts:
                record.status = PLAN_REJECTED
                if self._pending_id == plan_id:
                    self._pending_id = None
                record.detail = {
                    "message": "计划依赖的页已变动，整批退回，请重新试算",
                    "state_version_at_plan": record.version,
                    "current_state_version": self._version,
                    "conflicts": conflicts,
                }
                return self._plan_view(record)

            result = record.result
            # 1) 搬页：先落目的地（目的地保证在获选区间之外且空闲）
            for move in result.moves:
                src = self._get(move.pfn)
                dst = self._get(move.destination)
                dst.owner = move.owner
                dst.movable = src.movable
                dst.reserved = False
                src.owner = None
            # 2) 预留：获选区间整体预留，归属对应虚拟机，预留页不可再搬
            for vm_id, start, size in result.satisfied:
                for pfn in range(start, start + size):
                    page = self._get(pfn)
                    page.owner = vm_id
                    page.reserved = True
                    page.movable = False

            record.status = PLAN_CONFIRMED
            self._pending_id = None
            # 启动期限：从确认成功这一刻起计时；未填则为 None，照旧无到期处理
            confirmed_at = self._clock()
            record.confirmed_at = confirmed_at
            record.wait_seconds = wait_seconds
            record.deadline_at = (
                None if wait_seconds is None else confirmed_at + wait_seconds
            )
            self._bump()
            record.detail = {
                "message": "搬页与预留已一次完成",
                "state_version_after_commit": self._version,
            }
            return self._plan_view(record)

    # ---------- 虚拟机启动上报 ----------
    def report_boot(self, plan_id: str, vm_id: str) -> dict:
        with self._lock:
            # 上报前先做到期回收：迟到上报不能阻止回收发生
            self._sweep_due_plans()
            record = self._plans.get(plan_id)
            if record is None:
                raise NotFoundError(f"计划 {plan_id} 不存在")
            if record.status not in (PLAN_CONFIRMED, PLAN_EXPIRED):
                raise StoreError(
                    f"计划当前状态为 {record.status}，只有已确认计划能上报启动"
                )
            satisfied_ids = {vm for vm, _, _ in record.result.satisfied}
            if vm_id not in satisfied_ids:
                raise NotFoundError(
                    f"虚拟机 {vm_id} 不在计划 {plan_id} 的获选名单中"
                )
            if record.deadline_at is None:
                raise StoreError("该计划确认时未填启动等待秒数，无期限与上报流程")

            existing = record.boot_reports.get(vm_id)
            if existing is not None:
                # 已成功的上报重试仍返回成功，预留继续有效（幂等）
                existing["retry_count"] += 1
                return self._plan_view(record)

            # 首次上报必须在到期前；已被 sweep 回收或当前时刻已到期均算迟到
            now = self._clock()
            if now >= record.deadline_at or record.deadline_swept:
                raise LateReportError(
                    f"虚拟机 {vm_id} 的首次启动上报已超过到期时刻 "
                    f"{record.deadline_at}，其预留页已（或将）被回收"
                )
            record.boot_reports[vm_id] = {
                "reported_at": now,
                "retry_count": 0,
            }
            return self._plan_view(record)
