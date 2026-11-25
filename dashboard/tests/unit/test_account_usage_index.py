"""One account's quota list reads the sparse AccountUsageIndex."""
from __future__ import annotations

from tests import fixtures_scale as fx


def _scope(info):
    return frozenset(info["registered"])


def test_account_quotas_read_only_in_use_rows(monkeypatch):
    # Live: ~12k unused quota rows per partition left the first pages empty.
    with fx.scale_env(monkeypatch) as res:
        info = fx.seed(res, accounts=2)
        aid = info["registered"][0]
        with res.Table(fx.PREFIX + "ServiceQuotas").batch_writer() as w:
            for region in fx.REGIONS:
                for j in range(200):  # unused rows that sort before the used ones
                    w.put_item(Item={"pk": f"{aid}#{region}", "sk": f"aaa#U-{j:04d}", "account_id": aid,
                                     "region": region, "service_code": "aaa", "quota_code": f"U-{j:04d}",
                                     "quota_name": "Unused quota", "value": 0, "limit": 10})
        model = fx.read_model(res, page_budget=1)
        with fx.count_calls() as log:
            page = model.quotas(_scope(info), account_id=aid, limit=50)
        assert len(page.items) == 10 and {r["account_id"] for r in page.items} == {aid}
        assert set(log.ops()) == {"Query"}
