"""值班告警抑制台 —— 核心告警逻辑。

与 Web 框架完全解耦，便于单元测试。

概念模型：
- 依赖表 deps: dict[服务, set[上游服务]]，"A -> B" 表示 A 依赖 B，B 是 A 的上游。
- 服务状态 status: "ok" | "fault"。
- 通知去重 notified: 同一服务从故障到恢复（一个故障episode）最多通知一次，
  恢复时将其移出 notified，下一次故障可再次通知。

告警规则：
1. 服务故障时，沿依赖链（传递闭包）查找仍处于故障的上游：
   有 -> 暂缓通知（抑制）；没有 -> 立即通知。
2. 服务恢复时，只对该服务的直接或间接下游重新判断是否补发：
   仍故障、本episode尚未通知、且在当前依赖表下已无故障上游的下游才补发；
   与本次恢复无关链路上的故障服务不重新判断。
3. 同一次补发中，多个下游共用的上游链路只遍历一次（整图单次 BFS 传播故障），
   不按下游逐个重复做传递闭包；故障上游仍在的服务继续暂缓，
   同一轮故障每个服务最多通知一次。
4. 依赖表提交后先校验（必须无环），校验通过进入"待确认"状态；
   校验与待确认期间，故障/恢复仍按原表（及其常驻索引）处理。
   提交待确认表时即把反向依赖索引一并备好。
5. 确认换表时，按整份新表 + 当时的故障状态决定补发哪些通知，
   新表（含其依赖索引）、后续上报所用依赖数据与本次补发在同一把锁内原子生效；
   若换表失败（如确认时发现环），沿用原表，且本次换表不得留下任何通知。

常驻辅助数据（反向邻接表）只随服务数 V 与依赖边数 E 线性增长（O(V+E)），
不保存传递闭包这类超线性结构；所有传递计算均在请求内以线性遍历完成。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import asdict, dataclass

STATUS_OK = "ok"
STATUS_FAULT = "fault"

REASON_FAULT = "fault"                      # 故障即时通知
REASON_UPSTREAM_RECOVERED = "upstream_recovered"  # 上游恢复补发
REASON_TABLE_SWITCH = "table_switch"        # 换表补发


class TableFormatError(ValueError):
    """依赖表文本格式错误。"""


# ---------------------------------------------------------------------------
# 依赖表解析与校验
# ---------------------------------------------------------------------------

def normalize_table(raw) -> dict[str, set[str]]:
    """把 {服务: [上游...]} 规范化为 dict[str, set[str]]，并补全所有被引用服务。"""
    deps: dict[str, set[str]] = {}
    if raw is None:
        return deps
    if not isinstance(raw, dict):
        raise TableFormatError("依赖表必须是 {服务: [上游...]} 的映射")
    for svc, ups in raw.items():
        svc = str(svc).strip()
        if not svc:
            raise TableFormatError("服务名不能为空")
        deps.setdefault(svc, set())
        if isinstance(ups, str) or not hasattr(ups, "__iter__"):
            raise TableFormatError(f"服务 {svc} 的上游必须是列表")
        for up in ups:
            up = str(up).strip()
            if not up:
                raise TableFormatError(f"服务 {svc} 存在空的上游名")
            deps[svc].add(up)
            deps.setdefault(up, set())
    return deps


def find_cycle(deps: dict[str, set[str]]) -> list[str] | None:
    """检测依赖图中的环。返回环路径（首尾相接）或 None。迭代式 DFS，避免递归深度限制。"""
    color: dict[str, int] = {}  # 缺省=白, 1=灰(在栈中), 2=黑(已完成)
    for start in deps:
        if color.get(start):
            continue
        color[start] = 1
        path = [start]
        stack = [(start, iter(sorted(deps.get(start, ()))))]
        while stack:
            node, it = stack[-1]
            descended = False
            for nxt in it:
                c = color.get(nxt, 0)
                if c == 1:  # 回边 -> 发现环
                    idx = path.index(nxt)
                    return path[idx:] + [nxt]
                if c == 0:
                    color[nxt] = 1
                    path.append(nxt)
                    stack.append((nxt, iter(sorted(deps.get(nxt, ())))))
                    descended = True
                    break
            if not descended:
                stack.pop()
                path.pop()
                color[node] = 2
    return None


def parse_table_text(text: str) -> dict[str, set[str]]:
    """解析用户提交的依赖表文本。

    支持两种格式：
    1. 行格式，每行一条：
         A -> B     表示 A 依赖 B（B 是 A 的上游）
         A          单独一行，声明一个无依赖服务
         # 开头为注释
    2. JSON：
         {"dependencies": {"A": ["B"]}}
         {"edges": [["A", "B"]]}
         或直接 {"A": ["B"]}
    """
    text = (text or "").strip()
    if not text:
        return {}

    data = None
    if text[0] in "{[":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TableFormatError(f"JSON 解析失败: {exc}") from exc

    if data is not None:
        if isinstance(data, dict) and "dependencies" in data:
            return normalize_table(data["dependencies"])
        if isinstance(data, dict) and "edges" in data:
            edges = data["edges"]
            if not isinstance(edges, list):
                raise TableFormatError("edges 必须是 [[A, B], ...] 列表")
            raw: dict[str, list[str]] = {}
            for edge in edges:
                if not isinstance(edge, (list, tuple)) or len(edge) != 2:
                    raise TableFormatError(f"非法的边: {edge!r}")
                a, b = str(edge[0]).strip(), str(edge[1]).strip()
                raw.setdefault(a, []).append(b)
            return normalize_table(raw)
        if isinstance(data, dict):
            return normalize_table(data)
        raise TableFormatError("无法识别的 JSON 结构，应为 dependencies/edges/直接映射")

    raw: dict[str, list[str]] = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "->" in line:
            a, b = (part.strip() for part in line.split("->", 1))
            if not a or not b:
                raise TableFormatError(f"第 {lineno} 行格式错误: {line!r}")
            raw.setdefault(a, []).append(b)
        else:
            raw.setdefault(line, [])
    return normalize_table(raw)


# ---------------------------------------------------------------------------
# 依赖图：正向依赖 + 常驻反向邻接索引（空间 O(V+E)，不保存传递闭包）
# ---------------------------------------------------------------------------

class DependencyGraph:
    """一份依赖表的常驻数据。

    - deps:     正向邻接，服务 -> 其直接上游集合。
    - reverse:  反向邻接，上游 -> 直接依赖它的下游集合。
    两者条目数之和为 O(V+E)，随服务数与依赖边数线性增长。
    """

    __slots__ = ("deps", "reverse")

    def __init__(self, deps: dict[str, set[str]]):
        self.deps: dict[str, set[str]] = deps
        self.reverse: dict[str, set[str]] = {svc: set() for svc in deps}
        for svc, ups in deps.items():
            for up in ups:  # 规范化后的 deps 已保证 up 是图中节点
                self.reverse[up].add(svc)

    def downstream_closure(self, service: str) -> set[str]:
        """返回 service 的全部直接/间接下游（不含 service 自身）。

        沿反向邻接做一次 BFS，每个节点至多入队一次：O(V+E)。
        """
        affected: set[str] = set()
        queue = [service]
        head = 0
        while head < len(queue):
            node = queue[head]
            head += 1
            for down in self.reverse.get(node, ()):
                if down not in affected:
                    affected.add(down)
                    queue.append(down)
        return affected

    def blocked_downstreams(
        self, status: dict[str, str], scope: set[str] | None = None
    ) -> set[str]:
        """找出仍被某个故障上游（含传递上游）压住的服务。

        从当前所有故障服务出发，沿反向邻接做整图单次 BFS，把故障沿
        "上游 -> 下游" 方向传播一遍：被传播到的节点即存在故障上游。
        每个节点、每条边在同一次判断中至多经过一次，多个下游共用的
        上游链路不会被反复遍历。scope 给定时只保留该范围内的结果。
        复杂度 O(V+E)，辅助空间 O(V)。
        """
        blocked: set[str] = set()
        queue = [svc for svc, st in status.items() if st == STATUS_FAULT]
        head = 0
        while head < len(queue):
            node = queue[head]
            head += 1
            for down in self.reverse.get(node, ()):
                if down not in blocked:
                    blocked.add(down)
                    queue.append(down)
        if scope is not None:
            blocked &= scope
        return blocked

    def fault_upstreams(self, service: str, status: dict[str, str]) -> set[str]:
        """沿正向依赖链找出 service 当前处于故障状态的传递上游。"""
        seen: set[str] = set()
        bad: set[str] = set()
        stack = list(self.deps.get(service, ()))
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            if status.get(node, STATUS_OK) == STATUS_FAULT:
                bad.add(node)
            stack.extend(self.deps.get(node, ()))
        return bad


# ---------------------------------------------------------------------------
# 通知与告警中心
# ---------------------------------------------------------------------------

@dataclass
class Notification:
    id: int
    service: str
    message: str
    reason: str
    ts: float


class AlertCenter:
    """告警中心：持有全部状态，所有操作都在锁内完成，保证换表等操作的原子性。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.status: dict[str, str] = {}
            self._active_graph: DependencyGraph = DependencyGraph({})
            self._pending_graph: DependencyGraph | None = None
            self.notified: set[str] = set()
            self.inbox: list[Notification] = []
            self._next_id = 1

    # ---- 表对象与旧 dict 视图（兼容外部按 dict 读取/注入的用法） ----

    @property
    def active_table(self) -> dict[str, set[str]]:
        return self._active_graph.deps

    @property
    def pending_table(self) -> dict[str, set[str]] | None:
        return None if self._pending_graph is None else self._pending_graph.deps

    @pending_table.setter
    def pending_table(self, deps: dict[str, set[str]] | None) -> None:
        """直接注入待确认表（含环等失败路径测试用），索引随表一并构建。"""
        self._pending_graph = None if deps is None else DependencyGraph(deps)

    # ---- 内部工具（调用方须持锁） ----

    def _fault_upstreams(self, service: str, graph: DependencyGraph) -> set[str]:
        """沿依赖链（传递闭包）找出当前处于故障状态的上游。"""
        return graph.fault_upstreams(service, self.status)

    def _notify(self, service: str, reason: str) -> Notification | None:
        """发送通知；同一故障episode内已通知过则跳过。"""
        if service in self.notified:
            return None
        self.notified.add(service)
        note = Notification(
            id=self._next_id,
            service=service,
            message=f"服务 {service} 故障告警",
            reason=reason,
            ts=time.time(),
        )
        self._next_id += 1
        self.inbox.append(note)
        return note

    def _catch_up_downstreams(self, recovered: str, graph: DependencyGraph) -> list[str]:
        """恢复补发：只为 recovered 的直接/间接下游重新判断。

        1. 反向 BFS 取下游闭包（每个节点至多访问一次）；
        2. 整图单次故障传播 BFS 判定闭包内仍被故障上游压住的服务
           （共用上游链路只遍历一次）；
        3. 仍故障、本episode未通知且未被压住的下游才补发，
           故障上游仍在的继续暂缓，同一轮故障最多通知一次。
        """
        affected = graph.downstream_closure(recovered)
        if not affected:
            return []
        blocked = graph.blocked_downstreams(self.status, affected)
        sent: list[str] = []
        for svc in sorted(affected):
            if self.status.get(svc, STATUS_OK) != STATUS_FAULT or svc in self.notified:
                continue
            if svc in blocked:  # 仍有故障上游 -> 继续暂缓
                continue
            if self._notify(svc, REASON_UPSTREAM_RECOVERED):
                sent.append(svc)
        return sent

    # ---- 故障 / 恢复上报 ----

    def report_fault(self, service: str) -> dict:
        service = (service or "").strip()
        if not service:
            return {"ok": False, "error": "服务名不能为空"}
        with self._lock:
            self.status[service] = STATUS_FAULT
            bad = sorted(self._fault_upstreams(service, self._active_graph))
            if bad:
                # 有故障上游 -> 暂缓通知
                return {"ok": True, "service": service, "notified": False, "suppressed_by": bad}
            note = self._notify(service, REASON_FAULT)
            return {"ok": True, "service": service, "notified": note is not None, "suppressed_by": []}

    def report_recovery(self, service: str) -> dict:
        service = (service or "").strip()
        if not service:
            return {"ok": False, "error": "服务名不能为空"}
        with self._lock:
            self.status[service] = STATUS_OK
            # 故障episode结束，下次故障可重新通知
            self.notified.discard(service)
            # 只为该服务的直接/间接下游重新判断是否补发（无关链路不查）
            sent = self._catch_up_downstreams(service, self._active_graph)
            return {"ok": True, "recovered": service, "catch_up": sent}

    # ---- 依赖表：提交校验 -> 待确认 -> 确认启用 ----

    def submit_table(self, text: str) -> dict:
        """校验并暂存依赖表。

        校验/待确认期间告警仍按原表处理；待确认表的反向依赖索引在此
        一并构建备好，确认时无需再做图计算（环检测除外）。
        """
        try:
            deps = parse_table_text(text)
        except TableFormatError as exc:
            return {"ok": False, "error": str(exc)}
        cycle = find_cycle(deps)
        if cycle:
            return {"ok": False, "error": "依赖表存在环，拒绝提交", "cycle": cycle}
        with self._lock:
            self._pending_graph = DependencyGraph(deps)
            return {
                "ok": True,
                "services": len(deps),
                "edges": sum(len(v) for v in deps.values()),
                "message": "校验通过，待确认启用（期间告警仍按原表处理）",
            }

    def confirm_table(self) -> dict:
        """确认启用待确认的依赖表。

        成功：按整份新表 + 当前故障状态计算补发通知，然后新表（含其
        依赖索引）、后续上报所用依赖数据与本次补发在锁内原子切换。
        失败：沿用原表，本次换表不留下任何通知。
        """
        with self._lock:
            if self._pending_graph is None:
                return {"ok": False, "error": "没有待确认的依赖表"}
            candidate = self._pending_graph

            # 确认时再次校验；失败则沿用原表，且不做任何状态变更（不留通知）
            cycle = find_cycle(candidate.deps)
            if cycle:
                self._pending_graph = None
                return {"ok": False, "error": "依赖表存在环，启用失败，已沿用原表", "cycle": cycle}

            # 先算后改：按新表与当时的故障状态决定补发对象
            targets = [
                svc
                for svc in sorted(self.status)
                if self.status[svc] == STATUS_FAULT
                and svc not in self.notified
                and not self._fault_upstreams(svc, candidate)
            ]

            # 原子提交：换表（含反向索引）+ 补发
            self._active_graph = candidate
            self._pending_graph = None
            for svc in candidate.deps:
                self.status.setdefault(svc, STATUS_OK)
            sent = [svc for svc in targets if self._notify(svc, REASON_TABLE_SWITCH)]
            return {"ok": True, "message": "新依赖表已启用", "catch_up": sent}

    def discard_pending_table(self) -> dict:
        with self._lock:
            had = self._pending_graph is not None
            self._pending_graph = None
            return {"ok": True, "discarded": had}

    # ---- 收件箱与状态快照 ----

    def clear_inbox(self) -> dict:
        with self._lock:
            n = len(self.inbox)
            self.inbox.clear()
            return {"ok": True, "cleared": n}

    def snapshot(self) -> dict:
        with self._lock:
            services = []
            for name in sorted(self.status):
                entry = {
                    "name": name,
                    "status": self.status[name],
                    "notified": name in self.notified,
                }
                if self.status[name] == STATUS_FAULT and name not in self.notified:
                    entry["suppressed_by"] = sorted(
                        self._fault_upstreams(name, self._active_graph)
                    )
                services.append(entry)
            return {
                "services": services,
                "active_table": {k: sorted(v) for k, v in sorted(self._active_graph.deps.items())},
                "pending_table": (
                    {k: sorted(v) for k, v in sorted(self._pending_graph.deps.items())}
                    if self._pending_graph is not None
                    else None
                ),
                "inbox": [asdict(n) for n in reversed(self.inbox)],
            }
