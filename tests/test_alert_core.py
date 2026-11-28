"""核心告警逻辑测试，逐条对应需求。"""
import pytest

from app.alert_core import (
    AlertCenter,
    REASON_FAULT,
    REASON_TABLE_SWITCH,
    REASON_UPSTREAM_RECOVERED,
    TableFormatError,
    find_cycle,
    parse_table_text,
)


@pytest.fixture
def center():
    """已启用依赖表 web->db, cache->db, db->disk 的告警中心。"""
    c = AlertCenter()
    assert c.submit_table("web -> db\ncache -> db\ndb -> disk")["ok"]
    assert c.confirm_table()["ok"]
    c.clear_inbox()
    return c


def inbox_services(c: AlertCenter):
    return [n.service for n in c.inbox]


# ---------------------------------------------------------------- 故障上报

def test_fault_without_upstream_notifies(center):
    r = center.report_fault("web")
    assert r["notified"] is True
    assert inbox_services(center) == ["web"]
    assert center.inbox[0].reason == REASON_FAULT


def test_fault_with_fault_upstream_is_suppressed(center):
    center.report_fault("db")
    r = center.report_fault("web")
    assert r["notified"] is False
    assert r["suppressed_by"] == ["db"]
    assert inbox_services(center) == ["db"]  # 只有 db 的通知


def test_fault_upstream_is_transitive(center):
    # disk 故障 -> db 被抑制 -> web 沿链找到传递上游 disk/db
    center.report_fault("disk")
    r = center.report_fault("web")
    assert r["notified"] is False
    assert set(r["suppressed_by"]) == {"disk"}
    center.report_fault("db")
    r = center.report_fault("cache")
    assert set(r["suppressed_by"]) == {"db", "disk"}


def test_unknown_service_has_no_upstream_and_notifies(center):
    r = center.report_fault("newbie")
    assert r["notified"] is True


# ---------------------------------------------------------------- 恢复与补发

def test_recovery_triggers_catch_up(center):
    center.report_fault("db")
    center.report_fault("web")     # 被抑制
    center.report_fault("cache")   # 被抑制
    r = center.report_recovery("db")
    assert set(r["catch_up"]) == {"web", "cache"}
    assert center.inbox[-1].reason == REASON_UPSTREAM_RECOVERED


def test_catch_up_waits_until_all_upstreams_recovered(center):
    # web 依赖 db 和 cache（换一张表）
    c = AlertCenter()
    c.submit_table("web -> db\nweb -> cache")
    c.confirm_table()
    c.report_fault("db")
    c.report_fault("cache")
    c.report_fault("web")          # 被抑制
    r = c.report_recovery("db")    # cache 仍故障 -> 不补发
    assert r["catch_up"] == []
    r = c.report_recovery("cache") # 全部上游恢复 -> 补发 web
    assert r["catch_up"] == ["web"]


def test_recovery_of_unrelated_service_does_not_notify(center):
    center.report_fault("db")
    center.report_fault("web")     # 被抑制
    r = center.report_recovery("cache")  # cache 本来就没故障
    assert "web" not in r["catch_up"]


# ------------------------------------------------------- 每episode最多通知一次

def test_at_most_one_notification_per_episode(center):
    center.report_fault("web")
    center.report_fault("web")     # 重复上报
    center.report_fault("web")
    assert inbox_services(center) == ["web"]


def test_suppressed_then_catch_up_notifies_only_once(center):
    center.report_fault("db")
    center.report_fault("web")     # 抑制
    center.report_recovery("db")   # 补发 web
    center.report_recovery("disk") # 再次触发补发扫描
    assert inbox_services(center).count("web") == 1


def test_new_episode_after_recovery_notifies_again(center):
    center.report_fault("web")
    center.report_recovery("web")
    center.report_fault("web")     # 新的故障episode
    assert inbox_services(center) == ["web", "web"]


# ---------------------------------------------------------------- 依赖表校验

def test_cycle_table_rejected_at_submit():
    c = AlertCenter()
    r = c.submit_table("a -> b\nb -> c\nc -> a")
    assert r["ok"] is False
    assert r["cycle"][0] == r["cycle"][-1]  # 环路径首尾相接
    assert c.pending_table is None
    assert c.confirm_table()["ok"] is False  # 无待确认表


def test_self_loop_is_cycle():
    assert find_cycle(parse_table_text("a -> a")) == ["a", "a"]


def test_invalid_format_rejected():
    c = AlertCenter()
    assert c.submit_table("a -> ")["ok"] is False
    assert c.submit_table("{not json")["ok"] is False


def test_parse_json_forms():
    assert parse_table_text('{"dependencies": {"a": ["b"]}}') == {"a": {"b"}, "b": set()}
    assert parse_table_text('{"edges": [["a", "b"]]}') == {"a": {"b"}, "b": set()}
    assert parse_table_text('{"a": ["b"]}') == {"a": {"b"}, "b": set()}


def test_parse_line_format_with_comments_and_standalone():
    deps = parse_table_text("# 注释\na -> b\n\nsolo\n")
    assert deps == {"a": {"b"}, "b": set(), "solo": set()}


# ------------------------------------------- 校验/待确认期间告警仍按原表处理

def test_pending_table_does_not_affect_alerts(center):
    # 提交一份"web 无上游"的新表但不确认
    assert center.submit_table("web\ndb")["ok"]
    center.report_fault("db")
    r = center.report_fault("web")  # 仍按原表：web 上游 db 故障 -> 抑制
    assert r["notified"] is False
    assert r["suppressed_by"] == ["db"]


def test_failed_submission_keeps_previous_pending(center):
    assert center.submit_table("web")["ok"]
    assert center.submit_table("x -> y\ny -> x")["ok"] is False
    # 上一份待确认表未被破坏
    assert center.pending_table == {"web": set()}


# ---------------------------------------------------------------- 确认换表

def test_confirm_switch_catch_up_by_new_table(center):
    center.report_fault("db")
    center.report_fault("web")      # 原表下被抑制
    center.report_fault("cache")    # 原表下被抑制
    # 新表：web 不再依赖 db；cache 仍依赖 db
    assert center.submit_table("web\ncache -> db\ndb")["ok"]
    r = center.confirm_table()
    assert r["ok"] is True
    assert r["catch_up"] == ["web"]          # 只有 web 在新表下无故障上游
    assert center.inbox[-1].reason == REASON_TABLE_SWITCH
    # 换表后告警按新表
    assert center.active_table == {"web": set(), "cache": {"db"}, "db": set()}


def test_confirm_switch_uses_fault_state_at_that_moment(center):
    center.report_fault("db")
    center.report_fault("web")     # 抑制
    center.submit_table("web\ndb")
    center.report_recovery("db")   # 确认前 db 恢复 -> web 已被补发
    center.report_fault("db")      # db 再次故障
    r = center.confirm_table()
    # web 已通知过（本episode），换表不重复补发
    assert r["catch_up"] == []
    assert inbox_services(center).count("web") == 1


def test_failed_switch_keeps_old_table_and_leaves_no_notification(center):
    center.report_fault("db")
    center.report_fault("web")     # 抑制
    assert center.submit_table("web\ndb")["ok"]
    inbox_before = list(center.inbox)
    # 模拟确认时表被破坏出环（正常流程进不来，直接注入验证失败路径）
    center.pending_table = {"web": {"db"}, "db": {"web"}}
    r = center.confirm_table()
    assert r["ok"] is False
    assert "cycle" in r
    # 沿用原表：web 仍被 db 抑制；本次换表没有留下任何通知
    assert center.active_table == {"web": {"db"}, "cache": {"db"}, "db": {"disk"}, "disk": set()}
    assert center.inbox == inbox_before
    assert center.pending_table is None
    # 原表逻辑继续生效：db 恢复后仍应补发 web
    center.report_recovery("db")
    assert "web" in inbox_services(center)


def test_confirm_without_pending_fails():
    assert AlertCenter().confirm_table()["ok"] is False


def test_discard_pending(center):
    center.submit_table("web")
    assert center.discard_pending_table()["discarded"] is True
    assert center.confirm_table()["ok"] is False


# ---------------------------------------------------------------- Flask API

def test_http_end_to_end():
    from app import create_app

    client = create_app(AlertCenter()).test_client()
    assert client.get("/").status_code == 200

    r = client.post("/api/table/submit", json={"text": "web -> db"})
    assert r.status_code == 200 and r.get_json()["ok"]
    assert client.post("/api/table/confirm").get_json()["ok"]

    assert client.post("/api/fault", json={"service": "db"}).get_json()["notified"]
    r = client.post("/api/fault", json={"service": "web"}).get_json()
    assert r["suppressed_by"] == ["db"]

    r = client.post("/api/recovery", json={"service": "db"}).get_json()
    assert r["catch_up"] == ["web"]

    st = client.get("/api/state").get_json()
    assert {n["service"] for n in st["inbox"]} == {"db", "web"}

    # 环表被 API 拒绝
    r = client.post("/api/table/submit", json={"text": "a -> b\nb -> a"})
    assert r.status_code == 400

    assert client.post("/api/fault", json={"service": ""}).status_code == 400


# ---------------------------------------------- 恢复只重判直接/间接下游
def test_recovery_only_reevaluates_its_downstream_chain():
    # 两条互不相关的链路：a -> x，b -> y
    c = AlertCenter()
    c.submit_table("a -> x\nb -> y")
    c.confirm_table()
    c.report_fault("x")
    c.report_fault("a")   # 被 x 抑制
    c.report_fault("y")
    c.report_fault("b")   # 被 y 抑制
    r = c.report_recovery("x")
    assert r["catch_up"] == ["a"]          # 只重判 x 的下游
    # 无关链路上的 b 不被重新判断，仍被 y 压住
    st = {s["name"]: s for s in c.snapshot()["services"]}
    assert st["b"]["notified"] is False
    assert st["b"]["suppressed_by"] == ["y"]


def test_recovery_of_leaf_or_unknown_service_has_no_catch_up(center):
    center.report_fault("db")
    center.report_fault("web")  # 被抑制
    # disk 没有下游（本图中），恢复它不触发任何补发判断
    assert center.report_recovery("disk")["catch_up"] == []
    # 未出现在表中的服务恢复，同样无下游可查
    assert center.report_recovery("stranger")["catch_up"] == []
    assert "web" not in inbox_services(center)


def test_partial_recovery_keeps_downstream_suppressed_until_chain_clears():
    # 菱形共用上游：a/b -> x -> u
    c = AlertCenter()
    c.submit_table("a -> x\nb -> x\nx -> u")
    c.confirm_table()
    c.report_fault("u")
    c.report_fault("x")  # 被 u 抑制
    c.report_fault("a")  # 被 x/u 抑制
    c.report_fault("b")  # 被 x/u 抑制
    r = c.report_recovery("u")
    # u 恢复后 x 已无故障上游 -> 补发 x；a/b 仍有故障上游 x -> 继续暂缓
    assert r["catch_up"] == ["x"]
    r = c.report_recovery("x")
    assert set(r["catch_up"]) == {"a", "b"}
    assert inbox_services(c).count("a") == 1
    assert inbox_services(c).count("b") == 1


# ---------------------------------------------- 同一次上报共用上游只遍历一次
def test_shared_upstream_chain_traversed_once_per_report():
    c = AlertCenter()
    c.submit_table("a -> x\nb -> x\nx -> u")
    c.confirm_table()
    c.report_fault("u")
    c.report_fault("x")
    c.report_fault("a")
    c.report_fault("b")

    g = c._active_graph
    cls = type(g)
    closure_orig, blocked_orig = cls.downstream_closure, cls.blocked_downstreams
    calls = {"closure": 0, "blocked": 0}

    def closure_spy(self, service):
        calls["closure"] += 1
        return closure_orig(self, service)

    def blocked_spy(self, status, scope=None):
        calls["blocked"] += 1
        return blocked_orig(self, status, scope)

    cls.downstream_closure = closure_spy
    cls.blocked_downstreams = blocked_spy
    try:
        r = c.report_recovery("u")
    finally:
        cls.downstream_closure = closure_orig
        cls.blocked_downstreams = blocked_orig
    # 一次恢复上报：下游闭包一次、全图故障传播一次，不按下游逐个重复遍历
    assert calls == {"closure": 1, "blocked": 1}
    assert r["catch_up"] == ["x"]


def test_resident_indexes_are_linear_in_vertices_and_edges():
    from app.alert_core import DependencyGraph

    c = AlertCenter()
    c.submit_table("web -> db\ncache -> db\ndb -> disk")
    c.confirm_table()
    g = c._active_graph
    # 常驻结构只有正向/反向两份邻接表，不保存传递闭包
    assert DependencyGraph.__slots__ == ("deps", "reverse")
    v = len(g.deps)
    e = sum(len(ups) for ups in g.deps.values())
    assert v == 4 and e == 3
    assert len(g.reverse) == v                       # 每服务一条反向桶
    assert sum(len(downs) for downs in g.reverse.values()) == e  # 每边出现一次
    # 反向索引语义：db 的直接下游是 web/cache，disk 的直接下游是 db
    assert g.reverse["db"] == {"web", "cache"}
    assert g.reverse["disk"] == {"db"}
    assert g.reverse["web"] == set()


# ---------------------------------------------- 待确认表在提交时即备好索引
def test_pending_graph_index_prepared_and_isolated_from_active(center):
    assert center.submit_table("web\ndb")["ok"]
    pending = center._pending_graph
    assert pending is not None
    # 反向依赖数据已随提交备好，确认时无需再建
    assert set(pending.reverse) == {"web", "db"}
    assert all(v == set() for v in pending.reverse.values())
    # 待确认期间上报仍走原表（原表索引保持不变）
    center.report_fault("db")
    r = center.report_fault("web")
    assert r["notified"] is False and r["suppressed_by"] == ["db"]
    assert center._active_graph.deps["web"] == {"db"}


def test_confirm_switches_graph_atomically_and_uses_new_index(center):
    center.report_fault("db")
    center.report_fault("web")  # 原表下抑制
    assert center.submit_table("web\ncache -> db\ndb")["ok"]
    candidate = center._pending_graph
    r = center.confirm_table()
    assert r["ok"] and r["catch_up"] == ["web"]
    # 新表与其索引一并成为后续上报使用的依赖数据
    assert center._active_graph is candidate
    assert center._active_graph.reverse["db"] == {"cache"}
    assert center._pending_graph is None


def test_failed_switch_keeps_old_graph_indexes(center):
    center.report_fault("db")
    center.report_fault("web")
    old_graph = center._active_graph
    center.pending_table = {"web": {"db"}, "db": {"web"}}  # 注入环表
    r = center.confirm_table()
    assert r["ok"] is False
    # 原表及其反向索引完整沿用
    assert center._active_graph is old_graph
    assert center._active_graph.reverse["db"] == {"web", "cache"}
    center.report_recovery("db")
    assert "web" in inbox_services(center)

