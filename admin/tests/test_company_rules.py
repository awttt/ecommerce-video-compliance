"""公司审核规则：默认词进表，提交按条 diff，通过一条才改一条。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin import _client, _login  # noqa: E402


def _doc(client, headers, tenant_id=None):
    path = "/v1/company-rules" if tenant_id is None else f"/v1/company-rules?tenant_id={tenant_id}"
    response = client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _phrase(document, text, source="口播", category="价格"):
    return next(
        item
        for item in document["phrases"]
        if item["text"] == text and item["source"] == source and item["category"] == category
    )


def _submit(client, headers, changes):
    response = client.post("/v1/company-rules/submissions", headers=headers, json={"changes": changes})
    return response


def test_defaults_submit_review_and_direct_edit(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        from admin_app.db import session
        from admin_app.models import CompanyRule

        db = session()
        assert db.query(CompanyRule).count() == 0
        db.close()

        member = _login(client, "zhang@jiecheng.com")
        other = _login(client, "wang@jiecheng.com")
        company_admin = _login(client, "li@jiecheng.com")
        other_company = _login(client, "zhou@youpin.com")
        platform = _login(client, "admin@yujing.local")

        current = _doc(client, member)
        texts = {item["text"] for item in current["phrases"]}
        assert "到手" in texts
        assert "logo" in texts
        assert "夸大宣传" in current["categories"]
        daoshou = _phrase(current, "到手")
        logo = _phrase(current, "logo", "画面", "品牌")
        assert daoshou["id"] and logo["id"]

        same = client.put(
            "/v1/company-rules",
            headers=company_admin,
            json={
                "categories": current["categories"],
                "phrases": [
                    {"text": item["text"], "category": item["category"], "source": item["source"]}
                    for item in current["phrases"]
                ],
                "ignore_phrases": [],
                "note": "",
            },
        )
        assert same.status_code == 200, same.text
        kept_doc = same.json()
        assert _phrase(kept_doc, "到手")["id"] == daoshou["id"]
        assert _phrase(kept_doc, "logo", "画面", "品牌")["id"] == logo["id"]

        created = _submit(
            client,
            member,
            [
                {"op": "add", "target": "phrase", "after": {"text": "全 网最低", "category": "价格", "source": "口播"}},
                {"op": "add", "target": "ignore", "after": {"text": "包 邮"}},
                {"op": "update", "target": "note", "before": {"text": ""}, "after": {"text": "只补充"}},
            ],
        )
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["submitted"] == 3
        summaries = [item["summary"] for item in body["items"]]
        assert any("全网最低" in item for item in summaries)
        assert any("包邮" in item for item in summaries)
        assert all(item["status"] == "pending" for item in body["items"])
        phrase_id = next(item["id"] for item in body["items"] if item["target"] == "phrase")
        ignore_id = next(item["id"] for item in body["items"] if item["target"] == "ignore")
        note_id = next(item["id"] for item in body["items"] if item["target"] == "note")

        still = _doc(client, other)
        assert "到手" in {item["text"] for item in still["phrases"]}
        assert "全网最低" not in {item["text"] for item in still["phrases"]}
        assert still["ignore_phrases"] == []
        assert still["note"] == ""

        assert client.get("/v1/company-rules/submissions/pending", headers=member).status_code == 403
        platform_pending = client.get("/v1/company-rules/submissions/pending", headers=platform)
        assert platform_pending.status_code == 200, platform_pending.text
        assert {phrase_id, ignore_id, note_id} <= {item["id"] for item in platform_pending.json()}
        assert client.post(f"/v1/company-rules/submissions/{phrase_id}/approve", headers=member, json={}).status_code == 403
        cross = client.post(f"/v1/company-rules/submissions/{phrase_id}/approve", headers=other_company, json={})
        assert cross.status_code == 403
        assert "本公司" in cross.json()["detail"]

        pending = client.get("/v1/company-rules/submissions/pending", headers=company_admin)
        assert pending.status_code == 200, pending.text
        assert [item["id"] for item in pending.json()] == [phrase_id, ignore_id, note_id]
        assert client.get("/v1/company-rules/submissions/pending", headers=other_company).json() == []

        picture = _submit(
            client,
            member,
            [{"op": "add", "target": "phrase", "after": {"text": "绝对第一", "category": "夸大宣传", "source": "画面"}}],
        )
        assert picture.status_code == 400
        assert "口播" in picture.json()["detail"]
        guessed = _submit(
            client,
            member,
            [{"op": "update", "target": "note", "before": {"text": ""}, "after": {"text": "这里允许推测"}}],
        )
        assert guessed.status_code == 400
        assert "推测" in guessed.json()["detail"]
        empty = _submit(client, member, [])
        assert empty.status_code == 400
        assert "没有改动" in empty.json()["detail"]
        again = _submit(
            client,
            member,
            [{"op": "add", "target": "phrase", "after": {"text": "全网最低", "category": "价格", "source": "口播"}}],
        )
        assert again.status_code == 400
        assert "待审" in again.json()["detail"]

        passed = client.post(f"/v1/company-rules/submissions/{phrase_id}/approve", headers=company_admin, json={})
        assert passed.status_code == 200, passed.text
        assert passed.json()["status"] == "approved"
        approved = _doc(client, other)
        assert "全网最低" in {item["text"] for item in approved["phrases"]}
        assert "到手" in {item["text"] for item in approved["phrases"]}
        assert approved["ignore_phrases"] == []
        assert approved["note"] == ""
        assert _phrase(approved, "到手")["id"] == daoshou["id"]
        outsider = _doc(client, other_company)
        assert "全网最低" not in {item["text"] for item in outsider["phrases"]}
        assert "到手" in {item["text"] for item in outsider["phrases"]}

        missing = client.post(f"/v1/company-rules/submissions/{ignore_id}/reject", headers=company_admin, json={})
        assert missing.status_code == 400
        denied = client.post(
            f"/v1/company-rules/submissions/{ignore_id}/reject",
            headers=company_admin,
            json={"remark": "先不收"},
        )
        assert denied.status_code == 200, denied.text
        assert denied.json()["review_comment"] == "先不收"
        kept = _doc(client, member)
        assert kept["ignore_phrases"] == []
        assert "到手" in {item["text"] for item in kept["phrases"]}

        noted = client.post(f"/v1/company-rules/submissions/{note_id}/approve", headers=company_admin, json={})
        assert noted.status_code == 200, noted.text
        assert _doc(client, member)["note"] == "只补充"

        edited = client.put(
            "/v1/company-rules",
            headers=company_admin,
            json={
                "categories": ["价格", "规格"],
                "phrases": [{"text": "活动价", "category": "价格", "source": "口播"}],
                "ignore_phrases": [],
                "note": "",
            },
        )
        assert edited.status_code == 200, edited.text
        assert [item["text"] for item in edited.json()["phrases"]] == ["活动价"]
        assert edited.json()["phrases"][0]["id"]
        assert client.put(
            "/v1/company-rules",
            headers=member,
            json={"categories": ["价格"], "phrases": [{"text": "员工改", "category": "价格", "source": "口播"}]},
        ).status_code == 403
        assert client.put(
            "/v1/company-rules",
            headers=other_company,
            json={
                "tenant_id": current["tenant_id"],
                "categories": ["价格"],
                "phrases": [{"text": "越权", "category": "价格", "source": "口播"}],
            },
        ).status_code == 403

        forced = client.put(
            "/v1/company-rules",
            headers=platform,
            json={
                "tenant_id": current["tenant_id"],
                "categories": ["品牌"],
                "phrases": [{"text": "官方", "category": "品牌", "source": "口播"}],
            },
        )
        assert forced.status_code == 200, forced.text
        assert [item["text"] for item in _doc(client, member)["phrases"]] == ["官方"]
        assert client.put(
            "/v1/company-rules",
            headers=platform,
            json={"categories": ["价格"], "phrases": [{"text": "没选公司", "category": "价格", "source": "口播"}]},
        ).status_code == 400


def test_update_keeps_other_phrases_and_stale_review_waits(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        member = _login(client, "zhang@jiecheng.com")
        company_admin = _login(client, "li@jiecheng.com")
        current = _doc(client, member)
        daoshou = _phrase(current, "到手")
        logo_id = _phrase(current, "logo", "画面", "品牌")["id"]
        created = _submit(
            client,
            member,
            [
                {
                    "op": "update",
                    "target": "phrase",
                    "item_id": daoshou["id"],
                    "before": {"text": "到手", "category": "价格", "source": "口播"},
                    "after": {"text": "到手价", "category": "价格", "source": "口播"},
                }
            ],
        )
        assert created.status_code == 200, created.text
        submission_id = created.json()["items"][0]["id"]
        assert "修改" in created.json()["items"][0]["summary"]

        replaced = [
            {"text": item["text"], "category": item["category"], "source": item["source"]}
            for item in current["phrases"]
        ]
        for item in replaced:
            if item["text"] == "到手" and item["source"] == "口播" and item["category"] == "价格":
                item["text"] = "活动到手"
        edited = client.put(
            "/v1/company-rules",
            headers=company_admin,
            json={
                "categories": current["categories"],
                "phrases": replaced,
                "ignore_phrases": [],
                "note": "",
            },
        )
        assert edited.status_code == 200, edited.text
        assert _phrase(edited.json(), "活动到手")["id"] == daoshou["id"]
        assert _phrase(edited.json(), "logo", "画面", "品牌")["id"] == logo_id

        stale = client.post(f"/v1/company-rules/submissions/{submission_id}/approve", headers=company_admin, json={})
        assert stale.status_code == 400
        assert "已经变了" in stale.json()["detail"]
        pending = client.get("/v1/company-rules/submissions/pending", headers=company_admin).json()
        assert submission_id in [item["id"] for item in pending]
        assert _phrase(_doc(client, member), "活动到手")["text"] == "活动到手"


def test_admin_cannot_approve_own_rule_submission(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        company_admin = _login(client, "li@jiecheng.com")
        created = _submit(
            client,
            company_admin,
            [{"op": "add", "target": "phrase", "after": {"text": "管理员自提", "category": "品牌", "source": "口播"}}],
        )
        assert created.status_code == 200, created.text
        submission_id = created.json()["items"][0]["id"]
        own = client.post(f"/v1/company-rules/submissions/{submission_id}/approve", headers=company_admin, json={})
        assert own.status_code == 403
        assert "自己" in own.json()["detail"]

        from admin_app.db import session
        from admin_app.models import Member

        db = session()
        li = db.query(Member).filter(Member.email == "li@jiecheng.com").one()
        db.add(
            Member(
                tenant_id=li.tenant_id,
                email="li2@jiecheng.com",
                name="第二管理员",
                role="tenant_admin",
                password_hash="",
                status="active",
            )
        )
        db.commit()
        db.close()

        second = _login(client, "li2@jiecheng.com")
        queued = client.get("/v1/company-rules/submissions/pending", headers=second).json()
        assert submission_id in [item["id"] for item in queued]
        passed = client.post(f"/v1/company-rules/submissions/{submission_id}/approve", headers=second, json={})
        assert passed.status_code == 200, passed.text
        texts = {item["text"] for item in _doc(client, company_admin)["phrases"]}
        assert "管理员自提" in texts
        assert "到手" in texts


def test_relay_token_reads_company_rules(tmp_path, monkeypatch):
    def fake_account(token: str) -> dict:
        if token != "relay-token-for-test":
            raise AssertionError("unexpected token")
        return {"id": 5, "email": "zhang@jiecheng.com"}

    monkeypatch.setattr("admin_app.auth_relay.current_account", fake_account)
    with _client(tmp_path, monkeypatch) as client:
        via_relay = client.get("/v1/company-rules", headers={"Authorization": "Bearer relay-token-for-test"})
        assert via_relay.status_code == 200, via_relay.text
        assert "到手" in {item["text"] for item in via_relay.json()["phrases"]}
        assert "relay-token-for-test" not in via_relay.text


def test_platform_admin_cannot_submit_company_rules(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        platform = _login(client, "admin@yujing.local")
        response = _submit(
            client,
            platform,
            [{"op": "add", "target": "phrase", "after": {"text": "平台词", "category": "价格", "source": "口播"}}],
        )
        assert response.status_code == 403


def test_batch_review_company_rule_submissions(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        member = _login(client, "zhang@jiecheng.com")
        company_admin = _login(client, "li@jiecheng.com")
        other_company = _login(client, "zhou@youpin.com")

        before = _doc(client, member)
        version = before["version"]
        created = _submit(
            client,
            member,
            [
                {"op": "add", "target": "phrase", "after": {"text": "批量甲", "category": "价格", "source": "口播"}},
                {"op": "add", "target": "ignore", "after": {"text": "批量忽略"}},
                {"op": "update", "target": "note", "before": {"text": before["note"]}, "after": {"text": "批量说明"}},
            ],
        )
        assert created.status_code == 200, created.text
        items = created.json()["items"]
        phrase_id = next(item["id"] for item in items if item["target"] == "phrase")
        ignore_id = next(item["id"] for item in items if item["target"] == "ignore")
        note_id = next(item["id"] for item in items if item["target"] == "note")

        own = _submit(
            client,
            company_admin,
            [{"op": "add", "target": "phrase", "after": {"text": "管理员自提", "category": "品牌", "source": "口播"}}],
        )
        assert own.status_code == 200, own.text
        own_id = own.json()["items"][0]["id"]

        foreign = _submit(
            client,
            other_company,
            [{"op": "add", "target": "phrase", "after": {"text": "外公司词", "category": "价格", "source": "口播"}}],
        )
        assert foreign.status_code == 200, foreign.text
        foreign_id = foreign.json()["items"][0]["id"]

        noted = client.post(
            f"/v1/company-rules/submissions/{note_id}/approve",
            headers=company_admin,
            json={"remark": "单条"},
        )
        assert noted.status_code == 200, noted.text

        denied_member = client.post(
            "/v1/company-rules/submissions/batch-approve",
            headers=member,
            json={"ids": [phrase_id]},
        )
        assert denied_member.status_code == 403
        outsider_try = client.post(
            "/v1/company-rules/submissions/batch-reject",
            headers=other_company,
            json={"ids": [phrase_id], "remark": "不行"},
        )
        assert outsider_try.status_code == 200, outsider_try.text
        assert outsider_try.json()["succeeded"] == 0
        assert outsider_try.json()["failed"] == 1
        assert "本公司" in outsider_try.json()["results"][0]["detail"]
        still_pending = {
            item["id"] for item in client.get("/v1/company-rules/submissions/pending", headers=company_admin).json()
        }
        assert {phrase_id, ignore_id, own_id} <= still_pending

        assert client.post(
            "/v1/company-rules/submissions/batch-approve",
            headers=company_admin,
            json={"ids": []},
        ).status_code == 400
        bad_id = client.post(
            "/v1/company-rules/submissions/batch-approve",
            headers=company_admin,
            json={"ids": [0]},
        )
        assert bad_id.status_code == 400
        assert "编号" in bad_id.json()["detail"]
        too_many = client.post(
            "/v1/company-rules/submissions/batch-approve",
            headers=company_admin,
            json={"ids": list(range(1, 102))},
        )
        assert too_many.status_code == 400
        assert "100" in too_many.json()["detail"]
        missing_reason = client.post(
            "/v1/company-rules/submissions/batch-reject",
            headers=company_admin,
            json={"ids": [ignore_id], "remark": "  "},
        )
        assert missing_reason.status_code == 400
        assert "原因" in missing_reason.json()["detail"]
        long_reason = client.post(
            "/v1/company-rules/submissions/batch-reject",
            headers=company_admin,
            json={"ids": [ignore_id], "remark": "长" * 201},
        )
        assert long_reason.status_code == 400
        assert "200" in long_reason.json()["detail"]
        assert {phrase_id, ignore_id, own_id} <= {
            item["id"] for item in client.get("/v1/company-rules/submissions/pending", headers=company_admin).json()
        }

        mixed = client.post(
            "/v1/company-rules/submissions/batch-approve",
            headers=company_admin,
            json={"ids": [phrase_id, note_id, own_id, foreign_id, 999999, phrase_id], "remark": "可以"},
        )
        assert mixed.status_code == 200, mixed.text
        body = mixed.json()
        assert body["succeeded"] == 1
        assert body["failed"] == 4
        assert [item["id"] for item in body["results"]] == [phrase_id, note_id, own_id, foreign_id, 999999]
        by_id = {item["id"]: item for item in body["results"]}
        assert by_id[phrase_id]["ok"] is True
        assert by_id[phrase_id]["detail"] == ""
        assert by_id[phrase_id]["submission"]["status"] == "approved"
        assert by_id[phrase_id]["submission"]["review_comment"] == "可以"
        assert by_id[note_id]["ok"] is False and "已经审过了" in by_id[note_id]["detail"]
        assert by_id[own_id]["ok"] is False and "自己" in by_id[own_id]["detail"]
        assert by_id[foreign_id]["ok"] is False and "本公司" in by_id[foreign_id]["detail"]
        assert by_id[999999]["ok"] is False and "不存在" in by_id[999999]["detail"]
        assert by_id[999999]["submission"] is None

        approved = _doc(client, member)
        texts = {item["text"] for item in approved["phrases"]}
        assert "批量甲" in texts
        assert "管理员自提" not in texts
        assert "到手" in texts
        assert approved["note"] == "批量说明"
        assert approved["ignore_phrases"] == []
        assert approved["version"] == version + 2
        outsider = _doc(client, other_company)
        assert "批量甲" not in {item["text"] for item in outsider["phrases"]}
        assert "外公司词" not in {item["text"] for item in outsider["phrases"]}

        rejected = client.post(
            "/v1/company-rules/submissions/batch-reject",
            headers=company_admin,
            json={"ids": [ignore_id, 999999, own_id], "remark": "先不收"},
        )
        assert rejected.status_code == 200, rejected.text
        reject_body = rejected.json()
        assert reject_body["succeeded"] == 1
        assert reject_body["failed"] == 2
        ignored = next(item for item in reject_body["results"] if item["id"] == ignore_id)
        assert ignored["ok"] is True
        assert ignored["submission"]["status"] == "rejected"
        assert ignored["submission"]["review_comment"] == "先不收"
        assert _doc(client, member)["ignore_phrases"] == []
        pending_left = [item["id"] for item in client.get("/v1/company-rules/submissions/pending", headers=company_admin).json()]
        assert own_id in pending_left
        assert ignore_id not in pending_left
        assert phrase_id not in pending_left

        current = _doc(client, member)
        target = _phrase(current, "到手")
        follow = _submit(
            client,
            member,
            [
                {
                    "op": "update",
                    "target": "phrase",
                    "item_id": target["id"],
                    "before": {"text": "到手", "category": "价格", "source": "口播"},
                    "after": {"text": "到手价", "category": "价格", "source": "口播"},
                },
                {"op": "add", "target": "phrase", "after": {"text": "批量乙", "category": "规格", "source": "口播"}},
            ],
        )
        assert follow.status_code == 200, follow.text
        stale_id = next(item["id"] for item in follow.json()["items"] if item["op"] == "update")
        extra_id = next(item["id"] for item in follow.json()["items"] if item["op"] == "add")
        replaced = [
            {"text": item["text"], "category": item["category"], "source": item["source"]}
            for item in current["phrases"]
        ]
        for item in replaced:
            if item["text"] == "到手" and item["source"] == "口播" and item["category"] == "价格":
                item["text"] = "活动到手"
        edited = client.put(
            "/v1/company-rules",
            headers=company_admin,
            json={
                "categories": current["categories"],
                "phrases": replaced,
                "ignore_phrases": [],
                "note": current["note"],
            },
        )
        assert edited.status_code == 200, edited.text
        partial = client.post(
            "/v1/company-rules/submissions/batch-approve",
            headers=company_admin,
            json={"ids": [stale_id, extra_id]},
        )
        assert partial.status_code == 200, partial.text
        assert partial.json()["succeeded"] == 1
        assert partial.json()["failed"] == 1
        assert partial.json()["results"][0]["ok"] is False
        assert "已经变了" in partial.json()["results"][0]["detail"]
        assert partial.json()["results"][1]["ok"] is True
        latest = _doc(client, member)
        latest_texts = {item["text"] for item in latest["phrases"]}
        assert "活动到手" in latest_texts
        assert "批量乙" in latest_texts
        assert "到手价" not in latest_texts
        pending_after = [item["id"] for item in client.get("/v1/company-rules/submissions/pending", headers=company_admin).json()]
        assert stale_id in pending_after
        assert extra_id not in pending_after

        from admin_app.db import session
        from admin_app.models import AuditLog

        db = session()
        actions = [row.action for row in db.query(AuditLog).all()]
        db.close()
        assert actions.count("company_rule.approve") == 3
        assert actions.count("company_rule.reject") == 1


def test_platform_admin_reviews_company_rule_submissions(tmp_path, monkeypatch):
    """总管理员（platform_admin）可单条和批量审批各公司提交，普通用户仍然不行。"""
    with _client(tmp_path, monkeypatch) as client:
        member = _login(client, "zhang@jiecheng.com")
        company_admin = _login(client, "li@jiecheng.com")
        other_member = _login(client, "chen@youpin.com")
        other_company = _login(client, "zhou@youpin.com")
        platform = _login(client, "admin@yujing.local")

        platform_me = client.get("/v1/auth/me", headers=platform).json()
        admin_me = client.get("/v1/auth/me", headers=company_admin).json()
        member_me = client.get("/v1/auth/me", headers=member).json()
        assert platform_me["role"] == "platform_admin"
        assert platform_me["tenant_id"] is None
        assert set(platform_me["permissions"]) == {
            "audit.read.all",
            "image.workbench",
            "member.manage",
            "quota.allocate",
            "settings.write",
            "shared_rule.review",
            "tenant.manage",
            "usage.read.all",
        }
        assert set(admin_me["permissions"]) == {
            "audit.read.tenant",
            "image.workbench",
            "member.manage",
            "quota.allocate",
            "shared_rule.review",
            "shared_rule.submit",
            "usage.read.tenant",
        }
        assert set(member_me["permissions"]) == {
            "audit.read.self",
            "image.workbench",
            "shared_rule.submit",
            "usage.read.self",
        }
        assert platform_me["pending_rules"] == 0
        assert member_me["pending_rules"] == 0

        denied_submit = _submit(
            client,
            platform,
            [{"op": "add", "target": "phrase", "after": {"text": "总管自提", "category": "价格", "source": "口播"}}],
        )
        assert denied_submit.status_code == 403

        jie_before = _doc(client, member)
        you_before = _doc(client, other_member)
        jie_created = _submit(
            client,
            member,
            [
                {"op": "add", "target": "phrase", "after": {"text": "平台通过", "category": "价格", "source": "口播"}},
                {"op": "add", "target": "ignore", "after": {"text": "平台驳回"}},
                {"op": "add", "target": "phrase", "after": {"text": "平台批量甲", "category": "规格", "source": "口播"}},
            ],
        )
        assert jie_created.status_code == 200, jie_created.text
        jie_items = jie_created.json()["items"]
        approve_id = next(item["id"] for item in jie_items if "平台通过" in item["summary"])
        reject_id = next(item["id"] for item in jie_items if "平台驳回" in item["summary"])
        batch_jie_id = next(item["id"] for item in jie_items if "平台批量甲" in item["summary"])

        you_created = _submit(
            client,
            other_member,
            [
                {"op": "add", "target": "phrase", "after": {"text": "平台批量乙", "category": "品牌", "source": "口播"}},
                {"op": "add", "target": "ignore", "after": {"text": "平台批量驳回"}},
            ],
        )
        assert you_created.status_code == 200, you_created.text
        you_items = you_created.json()["items"]
        batch_you_id = next(item["id"] for item in you_items if "平台批量乙" in item["summary"])
        batch_reject_id = next(item["id"] for item in you_items if "平台批量驳回" in item["summary"])

        own = _submit(
            client,
            company_admin,
            [{"op": "add", "target": "phrase", "after": {"text": "管理员自提", "category": "品牌", "source": "口播"}}],
        )
        assert own.status_code == 200, own.text
        own_id = own.json()["items"][0]["id"]

        queued = client.get("/v1/company-rules/submissions/pending", headers=platform)
        assert queued.status_code == 200, queued.text
        queued_ids = [item["id"] for item in queued.json()]
        assert queued_ids == [approve_id, reject_id, batch_jie_id, batch_you_id, batch_reject_id, own_id]
        names = {item["id"]: item["tenant_name"] for item in queued.json()}
        assert names[approve_id] == "锦程商贸"
        assert names[batch_you_id] == "优品优选"
        company_pending = [item["id"] for item in client.get("/v1/company-rules/submissions/pending", headers=company_admin).json()]
        assert batch_you_id not in company_pending
        assert approve_id in company_pending
        assert client.get("/v1/auth/me", headers=platform).json()["pending_rules"] == 6
        assert client.get("/v1/auth/me", headers=company_admin).json()["pending_rules"] == 4
        assert client.get("/v1/auth/me", headers=other_company).json()["pending_rules"] == 2
        assert client.get("/v1/auth/me", headers=member).json()["pending_rules"] == 0

        assert client.get("/v1/company-rules/submissions/pending", headers=member).status_code == 403
        assert client.post(f"/v1/company-rules/submissions/{approve_id}/approve", headers=member, json={}).status_code == 403
        assert client.post(
            f"/v1/company-rules/submissions/{reject_id}/reject",
            headers=member,
            json={"remark": "员工不能驳"},
        ).status_code == 403
        assert client.post(
            "/v1/company-rules/submissions/batch-approve",
            headers=member,
            json={"ids": [approve_id]},
        ).status_code == 403
        assert client.post(
            "/v1/company-rules/submissions/batch-reject",
            headers=member,
            json={"ids": [reject_id], "remark": "员工不能驳"},
        ).status_code == 403
        cross = client.post(f"/v1/company-rules/submissions/{approve_id}/approve", headers=other_company, json={})
        assert cross.status_code == 403
        assert "本公司" in cross.json()["detail"]
        cross_batch = client.post(
            "/v1/company-rules/submissions/batch-approve",
            headers=other_company,
            json={"ids": [approve_id]},
        )
        assert cross_batch.status_code == 200, cross_batch.text
        assert cross_batch.json()["succeeded"] == 0
        assert cross_batch.json()["failed"] == 1
        assert "本公司" in cross_batch.json()["results"][0]["detail"]

        missing_reason = client.post(
            "/v1/company-rules/submissions/batch-reject",
            headers=platform,
            json={"ids": [reject_id]},
        )
        assert missing_reason.status_code == 400
        assert "原因" in missing_reason.json()["detail"]

        passed = client.post(
            f"/v1/company-rules/submissions/{approve_id}/approve",
            headers=platform,
            json={"remark": "总管通过"},
        )
        assert passed.status_code == 200, passed.text
        assert passed.json()["status"] == "approved"
        assert passed.json()["reviewer_name"] == "平台管理员"
        assert passed.json()["review_comment"] == "总管通过"
        jie_after = _doc(client, member)
        assert "平台通过" in {item["text"] for item in jie_after["phrases"]}
        assert "到手" in {item["text"] for item in jie_after["phrases"]}
        assert jie_after["version"] == jie_before["version"] + 1
        you_after_single = _doc(client, other_member)
        assert "平台通过" not in {item["text"] for item in you_after_single["phrases"]}
        assert "平台批量乙" not in {item["text"] for item in you_after_single["phrases"]}
        assert you_after_single["version"] == you_before["version"]

        rejected = client.post(
            f"/v1/company-rules/submissions/{reject_id}/reject",
            headers=platform,
            json={"remark": "先不收"},
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "rejected"
        assert rejected.json()["review_comment"] == "先不收"
        jie_rejected = _doc(client, member)
        assert jie_rejected["ignore_phrases"] == []
        assert jie_rejected["version"] == jie_after["version"]

        own_denied = client.post(f"/v1/company-rules/submissions/{own_id}/approve", headers=company_admin, json={})
        assert own_denied.status_code == 403
        assert "自己" in own_denied.json()["detail"]

        mixed = client.post(
            "/v1/company-rules/submissions/batch-approve",
            headers=platform,
            json={"ids": [batch_jie_id, batch_you_id, approve_id, own_id, 999999]},
        )
        assert mixed.status_code == 200, mixed.text
        assert mixed.json()["succeeded"] == 3
        assert mixed.json()["failed"] == 2
        mixed_by_id = {item["id"]: item for item in mixed.json()["results"]}
        assert mixed_by_id[batch_jie_id]["ok"] is True
        assert mixed_by_id[batch_you_id]["ok"] is True
        assert mixed_by_id[batch_you_id]["submission"]["reviewer_name"] == "平台管理员"
        assert mixed_by_id[own_id]["ok"] is True
        assert mixed_by_id[own_id]["submission"]["reviewer_name"] == "平台管理员"
        assert mixed_by_id[approve_id]["ok"] is False
        assert "已经审过了" in mixed_by_id[approve_id]["detail"]
        assert mixed_by_id[999999]["ok"] is False
        assert "不存在" in mixed_by_id[999999]["detail"]
        jie_batched = _doc(client, member)
        jie_texts = {item["text"] for item in jie_batched["phrases"]}
        assert "平台批量甲" in jie_texts
        assert "管理员自提" in jie_texts
        assert jie_batched["version"] == jie_rejected["version"] + 2

        batch_rejected = client.post(
            "/v1/company-rules/submissions/batch-reject",
            headers=platform,
            json={"ids": [batch_reject_id, batch_jie_id], "remark": "忽略词先不收"},
        )
        assert batch_rejected.status_code == 200, batch_rejected.text
        assert batch_rejected.json()["succeeded"] == 1
        assert batch_rejected.json()["failed"] == 1
        reject_by_id = {item["id"]: item for item in batch_rejected.json()["results"]}
        assert reject_by_id[batch_reject_id]["ok"] is True
        assert reject_by_id[batch_reject_id]["submission"]["status"] == "rejected"
        assert reject_by_id[batch_jie_id]["ok"] is False
        you_final = _doc(client, other_member)
        assert "平台批量乙" in {item["text"] for item in you_final["phrases"]}
        assert you_final["ignore_phrases"] == []
        assert you_final["version"] == you_before["version"] + 1
        assert "平台批量甲" not in {item["text"] for item in you_final["phrases"]}
        assert "管理员自提" not in {item["text"] for item in you_final["phrases"]}

        left = [item["id"] for item in client.get("/v1/company-rules/submissions/pending", headers=platform).json()]
        assert left == []
        assert client.get("/v1/auth/me", headers=platform).json()["pending_rules"] == 0

        shared = client.post(
            "/v1/shared-rules",
            headers=member,
            json={"word": "共享旧词", "category": "价格"},
        )
        assert shared.status_code == 200, shared.text
        shared_id = shared.json()["id"]
        assert client.get("/v1/shared-rules/pending", headers=platform).status_code == 403
        assert client.post(f"/v1/shared-rules/{shared_id}/approve", headers=platform, json={}).status_code == 403
        assert client.post(
            f"/v1/shared-rules/{shared_id}/reject",
            headers=platform,
            json={"remark": "不行"},
        ).status_code == 403
