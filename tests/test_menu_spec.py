import time

from agentbar.menu_spec import build_menu_spec, build_ring_progress, build_title


def test_menu_lists_each_codex_account_with_its_own_refresh():
    accounts = {
        "codex": ("Codex · 默认账号", 10, 20),
        "codex:0123456789abcdef": ("Codex · 工作", 80, 65),
        "codex:fedcba9876543210": ("Codex · 个人", 22, 31),
    }
    quota = {
        key: {
            "label": label, "fetched_at": time.time(),
            "windows": [
                {"label": "5h", "used_percent": short, "resets_at": time.time() + 3600},
                {"label": "7d", "used_percent": long},
            ],
        }
        for key, (label, short, long) in accounts.items()
    }
    snapshot = {"quota": quota, "title_provider": "codex:0123456789abcdef"}
    nodes = build_menu_spec(snapshot)
    for node, (key, (label, short, long)) in zip(nodes, accounts.items()):
        assert node["title"] == f"{label} — 5h {short}% · 7d {long}%"
        assert "重置" in node["children"][0]["title"]
        assert f"refresh_quota:{key}" in [child.get("action") for child in node["children"]]
    assert build_title(snapshot) == "80%"
    assert build_ring_progress(snapshot) == (0.8, 0.65)


def test_empty_and_stale_quota_have_no_progress():
    status = {
        "quota": {"codex": {
            "label": "Codex",
            "fetched_at": time.time() - 2000,
            "stale": True, "windows": [{"label": "5h", "used_percent": 70}],
        }},
        "title_provider": "codex",
    }
    assert "已过期" in build_menu_spec(status)[0]["title"]
    assert build_title(status) == ""
    assert build_ring_progress(status) == (None, None)
    empty = build_menu_spec({"quota": {}})
    assert empty[0]["title"] == "尚未启用额度来源"
    assert next(item for item in empty if item.get("action") == "refresh_all")["enabled"] is False
