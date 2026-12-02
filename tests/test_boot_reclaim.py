"""启动上报与到期回收的 API 集成测试。

通过替换全局 store 的时钟，在不真实等待的情况下模拟“确认 -> 上报 -> 到期 ->
懒回收 -> 重新分配”的完整时间线。
"""

import unittest

import httpx

from app import main as main_module
from app.main import app
from app.store import (
    BOOT_PENDING,
    BOOT_RECLAIMED,
    BOOT_STARTED,
    PLAN_CONFIRMED,
    PLAN_EXPIRED,
)


async def client():
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


# 12 页全空闲：vm-a 拿 [0,2)、vm-b 拿 [2,4)，无需搬页，便于精确断言页归属
FREE_PAGES = [{"pfn": i} for i in range(12)]


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class BootAndReclaimTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = FakeClock()
        main_module.store.set_clock(self.clock)
        self.c = await client()
        r = await self.c.post("/admin/pages", json={"pages": FREE_PAGES})
        self.assertEqual(r.status_code, 200)

    async def asyncTearDown(self):
        await self.c.aclose()

    async def _confirm_deadline_plan(self, wait=10):
        plan = (
            await self.c.post(
                "/plans",
                json={
                    "move_budget": 0,
                    "requests": [
                        {"vm_id": "vm-a", "size": 2},
                        {"vm_id": "vm-b", "size": 2},
                    ],
                },
            )
        ).json()
        r = await self.c.post(
            f"/plans/{plan['plan_id']}/confirm",
            json={"startup_wait_seconds": wait},
        )
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["status"], "confirmed")
        return body

    def _by_pfn(self, state):
        return {p["pfn"]: p for p in state["pages"]}

    async def test_confirm_with_deadline_starts_timer_and_shows_boot_status(self):
        body = await self._confirm_deadline_plan(wait=10)
        startup = body["startup"]
        self.assertEqual(startup["wait_seconds"], 10)
        self.assertIsNotNone(startup["confirmed_at"])
        self.assertAlmostEqual(
            startup["deadline_at"], startup["confirmed_at"] + 10, places=3
        )
        self.assertFalse(startup["deadline_due"])
        states = {b["vm_id"]: b["state"] for b in startup["boot_status"]}
        self.assertEqual(states, {"vm-a": BOOT_PENDING, "vm-b": BOOT_PENDING})

        # 预留生效：[0,4) 全部 reserved 且归属对应虚拟机
        by_pfn = self._by_pfn((await self.c.get("/state")).json())
        for pfn in range(4):
            self.assertTrue(by_pfn[pfn]["reserved"])
        self.assertEqual(by_pfn[0]["owner"], "vm-a")
        self.assertEqual(by_pfn[2]["owner"], "vm-b")

    async def test_boot_report_on_time_then_retry_is_idempotent_success(self):
        plan = await self._confirm_deadline_plan(wait=10)
        pid = plan["plan_id"]

        r = await self.c.post(f"/plans/{pid}/vms/vm-a/boot")
        self.assertEqual(r.status_code, 200)
        entry = next(
            b for b in r.json()["startup"]["boot_status"] if b["vm_id"] == "vm-a"
        )
        self.assertEqual(entry["state"], BOOT_STARTED)
        self.assertEqual(entry["retry_count"], 0)
        self.assertIsNotNone(entry["reported_at"])

        # 时间推进到到期之后再重试：已成功的上报重试仍返回成功
        self.clock.advance(15)
        r = await self.c.post(f"/plans/{pid}/vms/vm-a/boot")
        self.assertEqual(r.status_code, 200)
        entry = next(
            b for b in r.json()["startup"]["boot_status"] if b["vm_id"] == "vm-a"
        )
        self.assertEqual(entry["state"], BOOT_STARTED)
        self.assertEqual(entry["retry_count"], 1)
        # vm-a 的预留继续有效
        by_pfn = self._by_pfn((await self.c.get("/state")).json())
        self.assertTrue(by_pfn[0]["reserved"])
        self.assertEqual(by_pfn[0]["owner"], "vm-a")

    async def test_expiry_reclaims_only_unreported_whole_segments_on_state_query(self):
        plan = await self._confirm_deadline_plan(wait=10)
        pid = plan["plan_id"]
        # vm-a 按期上报，vm-b 沉默
        r = await self.c.post(f"/plans/{pid}/vms/vm-a/boot")
        self.assertEqual(r.status_code, 200)

        self.clock.advance(10)  # 此刻恰好到期，但懒回收尚未被任何操作触发
        before = (await self.c.get("/state")).json()
        # 到期但没有越过到期时刻（now < deadline 不成立、now == deadline 才成立）
        # state 查询本身会触发 sweep：恰好到期即应回收
        by_pfn = self._by_pfn(before)
        self.assertFalse(by_pfn[2]["reserved"])
        self.assertIsNone(by_pfn[2]["owner"])
        # vm-a 的整段保留
        for pfn in (0, 1):
            self.assertTrue(by_pfn[pfn]["reserved"])
            self.assertEqual(by_pfn[pfn]["owner"], "vm-a")
        # vm-b 未上报，整段 [2,4) 归为空闲页
        for pfn in (2, 3):
            self.assertFalse(by_pfn[pfn]["reserved"])
            self.assertIsNone(by_pfn[pfn]["owner"])
            self.assertTrue(by_pfn[pfn]["movable"])
        # 其余页未受影响
        self.assertIsNone(by_pfn[4]["owner"])

        plan_view = (await self.c.get(f"/plans/{pid}")).json()
        self.assertEqual(plan_view["status"], PLAN_EXPIRED)
        statuses = {b["vm_id"]: b["state"] for b in plan_view["startup"]["boot_status"]}
        self.assertEqual(statuses, {"vm-a": BOOT_STARTED, "vm-b": BOOT_RECLAIMED})
        reclaimed = plan_view["detail"]["reclaim"]["reclaimed_vms"]
        self.assertEqual([v["vm_id"] for v in reclaimed], ["vm-b"])
        self.assertEqual(reclaimed[0]["freed_pfns"], [2, 3])

    async def test_late_first_report_rejected_409_after_reclaim(self):
        plan = await self._confirm_deadline_plan(wait=10)
        pid = plan["plan_id"]
        self.clock.advance(11)
        # 迟到上报先触发回收，再以 409 拒绝
        r = await self.c.post(f"/plans/{pid}/vms/vm-b/boot")
        self.assertEqual(r.status_code, 409)
        self.assertIn("超过到期时刻", r.json()["detail"])
        # 页面确实已被回收
        by_pfn = self._by_pfn((await self.c.get("/state")).json())
        self.assertIsNone(by_pfn[2]["owner"])
        self.assertFalse(by_pfn[2]["reserved"])

    async def test_reclaimed_pages_can_be_reallocated_and_sweep_keeps_hands_off(self):
        plan = await self._confirm_deadline_plan(wait=10)
        pid = plan["plan_id"]
        self.clock.advance(11)
        # 触发点二：普通页申请（先回收，再在回收出的页上分配）
        r = await self.c.post(
            "/pages/allocate", json={"owner": "new-job", "pfn": 2}
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["owner"], "new-job")

        # 旧回收操作幂等：再次触发任何回收入口都不能动新主人
        self.clock.advance(100)
        r = await self.c.post(f"/plans/{pid}/vms/vm-b/boot")
        self.assertEqual(r.status_code, 409)  # 迟到上报依旧拒绝
        state = (await self.c.get("/state")).json()
        by_pfn = self._by_pfn(state)
        self.assertEqual(by_pfn[2]["owner"], "new-job")
        self.assertFalse(by_pfn[2]["reserved"])
        # 同段另一页仍是空闲
        self.assertIsNone(by_pfn[3]["owner"])

    async def test_reclaim_triggered_by_plan_trial_and_uses_fresh_ledger(self):
        plan = await self._confirm_deadline_plan(wait=10)
        pid = plan["plan_id"]
        # vm-a 按期上报保留 [0,2)；vm-b 沉默，到期后 [2,4) 被回收
        await self.c.post(f"/plans/{pid}/vms/vm-a/boot")
        self.clock.advance(11)
        # 触发点三：大页试算。回收后的 [2,4) 应能被新计划选中，
        # 而 vm-a 仍占着 [0,2)，起点 0 的区间不可用
        r = await self.c.post(
            "/plans",
            json={
                "move_budget": 0,
                "requests": [{"vm_id": "vm-c", "size": 2}],
            },
        )
        self.assertEqual(r.status_code, 200)
        starts = [s["start_pfn"] for s in r.json()["satisfied"]]
        self.assertEqual(starts, [2])
        # 旧计划已被标记过期
        old = (await self.c.get(f"/plans/{pid}")).json()
        self.assertEqual(old["status"], PLAN_EXPIRED)

    async def test_all_report_on_time_keeps_plan_confirmed_without_reclaim(self):
        plan = await self._confirm_deadline_plan(wait=10)
        pid = plan["plan_id"]
        await self.c.post(f"/plans/{pid}/vms/vm-a/boot")
        await self.c.post(f"/plans/{pid}/vms/vm-b/boot")
        self.clock.advance(20)
        state = (await self.c.get("/state")).json()
        by_pfn = self._by_pfn(state)
        for pfn in range(4):
            self.assertTrue(by_pfn[pfn]["reserved"])
        view = (await self.c.get(f"/plans/{pid}")).json()
        self.assertEqual(view["status"], PLAN_CONFIRMED)
        self.assertTrue(view["startup"]["deadline_swept"])

    async def test_plan_without_deadline_behaves_as_before(self):
        plan = (
            await self.c.post(
                "/plans",
                json={
                    "move_budget": 0,
                    "requests": [{"vm_id": "vm-a", "size": 2}],
                },
            )
        ).json()
        # 不带请求体确认，照旧无期限
        r = await self.c.post(f"/plans/{plan['plan_id']}/confirm")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIsNone(body["startup"]["wait_seconds"])
        self.assertIsNone(body["startup"]["deadline_at"])
        # 无期限计划不接受启动上报
        r = await self.c.post(f"/plans/{plan['plan_id']}/vms/vm-a/boot")
        self.assertEqual(r.status_code, 409)
        # 时间流逝也不触发任何回收
        self.clock.advance(999)
        state = (await self.c.get("/state")).json()
        by_pfn = self._by_pfn(state)
        self.assertTrue(by_pfn[0]["reserved"])
        self.assertEqual(by_pfn[0]["owner"], "vm-a")

    async def test_confirm_rejects_non_positive_wait_seconds(self):
        plan = (
            await self.c.post(
                "/plans",
                json={
                    "move_budget": 0,
                    "requests": [{"vm_id": "vm-a", "size": 2}],
                },
            )
        ).json()
        r = await self.c.post(
            f"/plans/{plan['plan_id']}/confirm",
            json={"startup_wait_seconds": 0},
        )
        self.assertEqual(r.status_code, 422)
        r = await self.c.post(
            f"/plans/{plan['plan_id']}/confirm",
            json={"startup_wait_seconds": -3},
        )
        self.assertEqual(r.status_code, 422)

    async def test_boot_report_unknown_plan_and_unknown_vm_are_404(self):
        plan = await self._confirm_deadline_plan(wait=10)
        r = await self.c.post("/plans/nope/vms/vm-a/boot")
        self.assertEqual(r.status_code, 404)
        r = await self.c.post(f"/plans/{plan['plan_id']}/vms/vm-ghost/boot")
        self.assertEqual(r.status_code, 404)

    async def test_boot_report_before_confirm_is_409(self):
        plan = (
            await self.c.post(
                "/plans",
                json={
                    "move_budget": 0,
                    "requests": [{"vm_id": "vm-a", "size": 2}],
                },
            )
        ).json()
        r = await self.c.post(f"/plans/{plan['plan_id']}/vms/vm-a/boot")
        self.assertEqual(r.status_code, 409)

    async def test_moved_normal_page_stays_at_destination_after_reclaim(self):
        # 6 页：[0,2) 两页都被可移动占用（搬它要 2 次，超预算）；[2,4) 中
        # pfn2 空闲、pfn3 被 app-y 占用（搬 1 次即可）；pfn4 是区间外唯一
        # 空闲目的地；pfn5 固定页，挡住 [4,6) 对齐区间。
        pages = [
            {"pfn": 0, "owner": "app-x", "movable": True},
            {"pfn": 1, "owner": "app-x", "movable": True},
            {"pfn": 2},
            {"pfn": 3, "owner": "app-y", "movable": True},
            {"pfn": 4},
            {"pfn": 5, "owner": "db", "movable": False},
        ]
        await self.c.post("/admin/pages", json={"pages": pages})
        plan = (
            await self.c.post(
                "/plans",
                json={
                    "move_budget": 1,
                    "requests": [{"vm_id": "vm-a", "size": 2}],
                },
            )
        ).json()
        self.assertEqual(len(plan["moves"]), 1)
        move = plan["moves"][0]
        self.assertEqual(move["pfn"], 3)
        self.assertEqual(move["destination"], 4)
        confirmed = (
            await self.c.post(
                f"/plans/{plan['plan_id']}/confirm",
                json={"startup_wait_seconds": 5},
            )
        ).json()
        pid = confirmed["plan_id"]
        # 搬页目的地的普通页归原主，未预留
        by_pfn = self._by_pfn((await self.c.get("/state")).json())
        self.assertEqual(by_pfn[move["destination"]]["owner"], move["owner"])
        self.assertFalse(by_pfn[move["destination"]]["reserved"])

        # vm-a 不上报，到期回收
        self.clock.advance(6)
        await self.c.get("/state")
        by_pfn = self._by_pfn((await self.c.get("/state")).json())
        # 搬走的普通页仍在目的地，归属不变
        self.assertEqual(by_pfn[move["destination"]]["owner"], move["owner"])
        # vm-a 的预留整段 [2,4) 回收为空闲
        for pfn in (2, 3):
            self.assertIsNone(by_pfn[pfn]["owner"])
            self.assertFalse(by_pfn[pfn]["reserved"])


if __name__ == "__main__":
    unittest.main()
