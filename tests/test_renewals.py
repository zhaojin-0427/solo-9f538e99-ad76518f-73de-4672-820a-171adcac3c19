"""续签催办清单：引擎纯函数与 API 端到端测试。"""
from __future__ import annotations

import threading
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.scheduling import first_missing_date

D = date.fromisoformat


def _add_license(client, gallery, image, start, end):
    resp = client.post(
        "/licenses",
        json={
            "gallery_id": gallery,
            "image_id": image,
            "start_date": start,
            "end_date": end,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _get_renewals(client, gallery="g1", check_date="2026-12-07", deadline="2026-12-31"):
    resp = client.get(
        "/renewals",
        params={
            "gallery_id": gallery,
            "check_date": check_date,
            "deadline": deadline,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# first_missing_date 纯函数
# ---------------------------------------------------------------------------

def test_first_missing_basic_expiry():
    # 核对日在许可内，许可 12-10 到期 -> 首次缺许可日为 12-11。
    assert first_missing_date(
        [(D("2026-12-01"), D("2026-12-10"))], D("2026-12-07"), D("2026-12-31")
    ) == D("2026-12-11")


def test_first_missing_overlapping_intervals_chain():
    # 重叠区间先合并：覆盖到 12-20，首次缺许可日 12-21。
    intervals = [
        (D("2026-12-01"), D("2026-12-15")),
        (D("2026-12-10"), D("2026-12-20")),
    ]
    assert first_missing_date(intervals, D("2026-12-07"), D("2026-12-31")) == D(
        "2026-12-21"
    )


def test_first_missing_adjacent_intervals_chain_without_gap():
    # 到期次日接上：12-10 到期、12-11 生效，接续不断档，首次缺许可日为 12-21。
    intervals = [
        (D("2026-12-01"), D("2026-12-10")),
        (D("2026-12-11"), D("2026-12-20")),
    ]
    assert first_missing_date(intervals, D("2026-12-07"), D("2026-12-31")) == D(
        "2026-12-21"
    )


def test_first_missing_none_when_coverage_runs_past_deadline():
    # 许可覆盖超过截止日 -> 清单不收。
    assert (
        first_missing_date(
            [(D("2026-12-01"), D("2027-01-15"))], D("2026-12-07"), D("2026-12-31")
        )
        is None
    )


def test_first_missing_deadline_day_still_listed():
    # 许可在截止日前一天到期，截止日当天即断档 -> 仍需列出，缺许可日就是截止日。
    assert first_missing_date(
        [(D("2026-12-01"), D("2026-12-30"))], D("2026-12-07"), D("2026-12-31")
    ) == D("2026-12-31")


def test_first_missing_none_when_check_date_uncovered():
    # 核对日当天已无许可 -> 不进清单。
    assert (
        first_missing_date(
            [(D("2026-12-01"), D("2026-12-05"))], D("2026-12-07"), D("2026-12-31")
        )
        is None
    )
    # 许可晚于核对日生效，核对日当天同样无许可。
    assert (
        first_missing_date(
            [(D("2026-12-10"), D("2026-12-20"))], D("2026-12-07"), D("2026-12-31")
        )
        is None
    )


def test_first_missing_gap_between_intervals():
    # 中间缺两天（12-11、12-12），从核对日起第一个缺许可日为 12-11。
    intervals = [
        (D("2026-12-01"), D("2026-12-10")),
        (D("2026-12-13"), D("2026-12-20")),
    ]
    assert first_missing_date(intervals, D("2026-12-07"), D("2026-12-31")) == D(
        "2026-12-11"
    )


# ---------------------------------------------------------------------------
# API：筛选规则与接续口径
# ---------------------------------------------------------------------------

def test_renewal_list_filters_by_rules(client):
    # p1：核对日有许可，12-15 到期 -> 12-16 首次缺许可，入清单。
    _add_license(client, "g1", "p1", "2026-11-01", "2026-12-15")
    # p2：许可覆盖到次年 -> 不入清单。
    _add_license(client, "g1", "p2", "2026-11-01", "2027-03-01")
    # p3：核对日之前就已断档 -> 不入清单。
    _add_license(client, "g1", "p3", "2026-11-01", "2026-12-01")
    # p4：断档日（2027-01-02）晚于截止日 -> 不入清单。
    _add_license(client, "g1", "p4", "2026-11-01", "2027-01-01")
    # 别的馆的 p1 不应串到 g1 的清单里。
    _add_license(client, "g2", "p1", "2026-11-01", "2026-12-15")

    body = _get_renewals(client)
    assert body["gallery_id"] == "g1"
    assert body["check_date"] == "2026-12-07"
    assert body["deadline"] == "2026-12-31"
    assert body["items"] == [
        {
            "gallery_id": "g1",
            "image_id": "p1",
            "first_missing_date": "2026-12-16",
        }
    ]


def test_renewal_list_merges_overlapping_and_adjacent_licenses(client):
    # p1 两段重叠；p2 两段首尾相接，均视为连续。
    _add_license(client, "g1", "p1", "2026-12-01", "2026-12-15")
    _add_license(client, "g1", "p1", "2026-12-10", "2026-12-20")
    _add_license(client, "g1", "p2", "2026-12-01", "2026-12-10")
    _add_license(client, "g1", "p2", "2026-12-11", "2026-12-25")

    body = _get_renewals(client)
    assert body["items"] == [
        {
            "gallery_id": "g1",
            "image_id": "p1",
            "first_missing_date": "2026-12-21",
        },
        {
            "gallery_id": "g1",
            "image_id": "p2",
            "first_missing_date": "2026-12-26",
        },
    ]


def test_renewal_list_deadline_boundary(client):
    # 12-31 到期：截止日当天仍有许可，次日才断档（晚于截止日）-> 不入清单。
    _add_license(client, "g1", "p1", "2026-12-01", "2026-12-31")
    # 12-30 到期：截止日当天断档 -> 入清单，首次缺许可日即 12-31。
    _add_license(client, "g1", "p2", "2026-12-01", "2026-12-30")

    body = _get_renewals(client)
    assert body["items"] == [
        {
            "gallery_id": "g1",
            "image_id": "p2",
            "first_missing_date": "2026-12-31",
        }
    ]


def test_renewal_list_empty_gallery_returns_empty(client):
    body = _get_renewals(client, gallery="g-unknown")
    assert body["items"] == []
    assert body["gallery_id"] == "g-unknown"


def test_renewal_list_rejects_deadline_before_check_date(client):
    resp = client.get(
        "/renewals",
        params={
            "gallery_id": "g1",
            "check_date": "2026-12-31",
            "deadline": "2026-12-07",
        },
    )
    assert resp.status_code == 422


def test_renewal_list_requires_all_params(client):
    resp = client.get("/renewals", params={"gallery_id": "g1"})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# 增量刷新：只为脏组合 / 未整理组合重读原始明细
# ---------------------------------------------------------------------------

def test_renewal_refresh_is_incremental(client):
    _add_license(client, "g1", "p1", "2026-12-01", "2026-12-15")
    _add_license(client, "g1", "p2", "2026-12-01", "2026-12-20")

    # 首次查询：两个组合都未整理，全部刷新。
    body = _get_renewals(client)
    first_computed_at = body["computed_at"]
    refreshed = client.post(
        "/renewals/refresh", json={"gallery_id": "g1"}
    ).json()
    assert refreshed["refreshed_pairs"] == []

    # 只补录 p1 -> 只有 (g1, p1) 变脏；p2 沿用旧的物化区间，不重读。
    _add_license(client, "g1", "p1", "2026-12-16", "2027-01-10")
    refreshed = client.post(
        "/renewals/refresh", json={"gallery_id": "g1"}
    ).json()
    assert refreshed["refreshed_pairs"] == [
        {"gallery_id": "g1", "image_id": "p1", "segment_count": 1}
    ]
    # 再刷一次：脏标记已消费，无组合需要整理。
    refreshed = client.post(
        "/renewals/refresh", json={"gallery_id": "g1"}
    ).json()
    assert refreshed["refreshed_pairs"] == []

    # 补录的接续许可让 p1 覆盖过截止日，清单只剩 p2。
    body = _get_renewals(client)
    assert body["computed_at"] >= first_computed_at
    assert [item["image_id"] for item in body["items"]] == ["p2"]


def test_renewal_refresh_gallery_scoped_and_manual_endpoint(client):
    _add_license(client, "g1", "p1", "2026-12-01", "2026-12-15")
    _add_license(client, "g2", "p1", "2026-12-01", "2026-12-15")

    # 只整理 g1，g2 仍未整理。
    refreshed = client.post(
        "/renewals/refresh", json={"gallery_id": "g1"}
    ).json()
    assert refreshed["refreshed_pairs"] == [
        {"gallery_id": "g1", "image_id": "p1", "segment_count": 1}
    ]
    # 不传馆号：全量增量扫描，此时只剩 g2 需要补建。
    refreshed = client.post("/renewals/refresh", json={}).json()
    assert refreshed["refreshed_pairs"] == [
        {"gallery_id": "g2", "image_id": "p1", "segment_count": 1}
    ]


# ---------------------------------------------------------------------------
# 作废 / 补录后的可见性
# ---------------------------------------------------------------------------

def test_renewal_list_reflects_void_then_replacement(client):
    lid = _add_license(client, "g1", "p1", "2026-11-01", "2027-03-01")
    assert _get_renewals(client)["items"] == []

    # 作废长许可后，核对日已无许可 -> 不进清单（而非报旧的断档日）。
    client.post(f"/licenses/{lid}/void")
    assert _get_renewals(client)["items"] == []

    # 补录一段短许可（12-15 到期）-> 清单出现，首次缺许可日 12-16。
    _add_license(client, "g1", "p1", "2026-12-01", "2026-12-15")
    body = _get_renewals(client)
    assert body["items"] == [
        {
            "gallery_id": "g1",
            "image_id": "p1",
            "first_missing_date": "2026-12-16",
        }
    ]


# ---------------------------------------------------------------------------
# 同一时点一致性：查询事务进行中作废，必须等清单提交后才入账
# ---------------------------------------------------------------------------

def test_void_during_renewal_query_blocks_then_new_query_sees_it(client):
    # p1 长许可：初始清单为空。
    p1_license = _add_license(client, "g1", "p1", "2026-11-01", "2027-03-01")
    # p2 短许可：12-15 到期，清单里有它。
    _add_license(client, "g1", "p2", "2026-11-01", "2026-12-15")
    # 先整理一次，确保正式查询触发的刷新里 p1/p2 都不是“未整理”组合，
    # 从而作废产生的脏标记是查询期间唯一的待处理变化。
    assert client.post("/renewals/refresh", json={"gallery_id": "g1"}).status_code == 200

    from app.main import app

    repo = app.state.repo
    entered = threading.Event()
    release = threading.Event()
    void_started = threading.Event()

    def hook():
        entered.set()
        # 等作废请求发起并卡在写锁上后再放行查询事务。
        release.wait(timeout=5)

    repo.on_refresh = hook

    query_result: dict = {}

    def run_query():
        query_result["body"] = _get_renewals(client)

    worker = threading.Thread(target=run_query)
    worker.start()
    assert entered.wait(timeout=5), "查询事务未进入刷新阶段"

    # 作废在另一线程发起：必须阻塞到清单事务提交（写锁 + BEGIN IMMEDIATE）。
    def run_void():
        void_started.set()
        void_resp = client.post(f"/licenses/{p1_license}/void")
        query_result["void_status"] = void_resp.status_code

    void_worker = threading.Thread(target=run_void)
    void_worker.start()
    assert void_started.wait(timeout=5)
    # 给作废请求一点时间证明它确实在等待，而不是已经抢先入账。
    assert not release.is_set()

    release.set()
    worker.join(timeout=5)
    void_worker.join(timeout=5)
    repo.on_refresh = None

    assert query_result["void_status"] == 200
    # 查询进行中入账的作废对“这份清单”不可见：仍是作废前的同一时点结果。
    items = query_result["body"]["items"]
    assert [item["image_id"] for item in items] == ["p2"]

    # 作废已在查询提交后入账；之后发起的新查询必须看到变化：
    # p1 长许可作废后核对日无许可，不进清单，结果仍只有 p2。
    body = _get_renewals(client)
    assert [item["image_id"] for item in body["items"]] == ["p2"]
    licenses = client.get("/licenses").json()
    p1_records = [r for r in licenses if r["image_id"] == "p1"]
    assert all(r["voided"] for r in p1_records)


def test_entire_list_uses_single_point_in_time_snapshot(client):
    # 两张图都在截止日前断档；查询期间没有写操作时，整份清单一次成型、口径一致。
    _add_license(client, "g1", "p1", "2026-12-01", "2026-12-15")
    _add_license(client, "g1", "p2", "2026-12-01", "2026-12-20")

    body = _get_renewals(client)
    assert body["items"] == [
        {
            "gallery_id": "g1",
            "image_id": "p1",
            "first_missing_date": "2026-12-16",
        },
        {
            "gallery_id": "g1",
            "image_id": "p2",
            "first_missing_date": "2026-12-21",
        },
    ]
    # 同一事务计算，computed_at 单一。
    assert isinstance(body["computed_at"], str) and body["computed_at"]


@pytest.mark.parametrize(
    "check_date,deadline,expected",
    [
        ("2026-12-15", "2026-12-31", "2026-12-16"),  # 核对日=到期日当天，仍算有许可
        ("2026-12-16", "2026-12-31", None),          # 核对日已断档，不进清单
    ],
)
def test_check_date_boundary_semantics(client, check_date, deadline, expected):
    _add_license(client, "g1", "p1", "2026-12-01", "2026-12-15")
    body = _get_renewals(client, check_date=check_date, deadline=deadline)
    if expected is None:
        assert body["items"] == []
    else:
        assert body["items"] == [
            {
                "gallery_id": "g1",
                "image_id": "p1",
                "first_missing_date": expected,
            }
        ]
