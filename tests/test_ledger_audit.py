from __future__ import annotations

import tempfile
import unittest
import zipfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from ledger_audit.adapters.alipay import parse_alipay_csv_text
from ledger_audit.adapters.alipay_mail import extract_alipay_zip_to_inbox
from ledger_audit.adapters.cmb_mail import (
    parse_credit_statement_html,
    parse_daily_credit_balance,
    parse_daily_credit_html,
    parse_debit_text,
)
from ledger_audit.adapters.wechat import parse_wechat_csv_text
from ledger_audit.engine.balance_checker import check_account_balance
from ledger_audit.engine.enricher import build_enrichment_index, lookup_enrichment
from ledger_audit.engine.reconciler import audit_account_period
from ledger_audit.models import BalanceSnapshot, NormalizedTx
from ledger_audit.store import LedgerStore


def _tx(
    uid: str,
    adapter: str,
    acct: str,
    kind: str,
    d: date,
    amt: str,
    desc: str = "",
    bill_type: int = 0,
    target_acct: str | None = None,
    post_date: date | None = None,
) -> NormalizedTx:
    dec = Decimal(amt)
    return NormalizedTx(
        uid=uid,
        adapter=adapter,
        source_detail="test",
        account_key=acct,
        kind=kind,
        trans_date=d,
        post_date=post_date or d,
        trans_time=datetime(d.year, d.month, d.day, 12, 0, 0),
        amount=dec,
        signed_amount=dec if kind in ("expense", "installment", "transfer_out") else -dec,
        merchant=desc,
        description=desc,
        account_name=acct,
        target_account_key=target_acct,
        raw_ref=uid,
        extra={"bill_type": bill_type},
    )


class TestParsers(unittest.TestCase):
    def test_parse_cmb_statement_rollover_and_balance(self) -> None:
        html = """
        <div>2025/12/16-2026/01/15</div>
        <div>¥ 20,000.00</div>
        <div>¥ 1,234.56</div>
        <div>¥ 123.45</div>
        <div>2026/02/03</div>
        <div>还款</div>
        <tr><td>1230</td><td>手机银行还款</td><td>¥ -500.00</td><td>1234</td><td>-500.00</td></tr>
        <div>退款</div>
        <tr><td>0102</td><td>0103</td><td>支付宝-示例店铺</td><td>¥ -20.00</td><td>1234</td><td>CN</td><td>-20.00</td></tr>
        <div>消费</div>
        <tr><td>1228</td><td>1229</td><td>京东支付-示例餐饮</td><td>¥ 34.60</td><td>1234</td><td>CN</td><td>34.60</td></tr>
        <div>★</div>
        """
        parsed = parse_credit_statement_html(html, email_rowid=101, sent_time="2026-01-16 10:00:00")
        self.assertIsNotNone(parsed)
        meta, txs = parsed
        self.assertEqual(meta.cycle_name, "2026-01")
        self.assertEqual(meta.account_key, "credit_1234")
        self.assertEqual(meta.new_balance, Decimal("1234.56"))
        self.assertEqual(len(txs), 3)
        by_kind = {t.kind: t for t in txs}
        self.assertEqual(by_kind["repay"].trans_date, date(2025, 12, 30))
        self.assertEqual(by_kind["refund"].trans_date, date(2026, 1, 2))
        self.assertEqual(by_kind["expense"].trans_date, date(2025, 12, 28))
        self.assertEqual(by_kind["expense"].amount, Decimal("34.60"))

    def test_parse_daily_credit(self) -> None:
        html = """
        <div>2026/12/14 您的消费明细如下：</div>
        <div>08:48:06</div><div>CNY 103.80</div><div>尾号1234 消费 京东支付-测试商贸</div>
        <div>14:11:22</div><div>CNY 12.50</div><div>尾号1234 退货 支付宝-测试退货</div>
        """
        txs = parse_daily_credit_html(html, email_rowid=202)
        self.assertEqual(len(txs), 2)
        self.assertEqual(txs[0].account_key, "credit_1234")
        self.assertEqual(txs[0].kind, "expense")
        self.assertEqual(txs[0].amount, Decimal("103.80"))
        self.assertEqual(txs[1].kind, "refund")
        self.assertEqual(txs[1].amount, Decimal("12.50"))

    def test_parse_debit_variants(self) -> None:
        samples = [
            ("您账户5678于12月01日19:48在财付通-微信支付快捷支付12.40元，余额2000.00", "expense", Decimal("12.40")),
            ("您账户5678于11月30日13:27向尾号为1234的信用卡还款人民币5000.00元，余额2012.40元。", "repay", Decimal("5000.00")),
            ("您账户5678于11月30日13:15入账工资，人民币10000.00，余额人民币7012.40。", "income", Decimal("10000.00")),
            ("招商银行支付鼓励金已于05月16日11:49成功入账至您的招商银行储蓄卡5678，人民币2.00元，余额3000.00元", "income", Decimal("2.00")),
        ]
        for idx, (text, exp_kind, exp_amt) in enumerate(samples):
            tx = parse_debit_text(text, email_rowid=300 + idx, sent_time="2026-12-01 20:00:00")
            self.assertIsNotNone(tx, text)
            self.assertEqual(tx.account_key, "debit_5678")
            self.assertEqual(tx.kind, exp_kind)
            self.assertEqual(tx.amount, exp_amt)

    def test_alipay_and_wechat_parsers_and_enrichment(self) -> None:
        alipay_csv = (
            "交易时间,交易分类,交易对方,商品说明,收/支,金额,收/付款方式,交易状态,交易订单号\n"
            "2026-12-01 10:00:00,餐饮美食,示例便利店,冰美式咖啡,支出,9.90,招商银行信用卡(1234),交易成功,ALI001\n"
            "2026-12-01 03:00:00,投资理财,基金公司,余额宝-2026.11.30-收益发放,不计收支,0.05,余额宝,交易成功,ALI002\n"
        )
        atxs = parse_alipay_csv_text(alipay_csv)
        self.assertEqual(len(atxs), 1)
        idx = build_enrichment_index(atxs)
        bank_tx = _tx("b1", "cmb_mail", "credit_1234", "expense", date(2026, 12, 1), "9.90", "支付宝-示例便利店")
        self.assertIn("冰美式咖啡", lookup_enrichment(bank_tx, idx))

        wechat_csv = (
            "交易时间,交易类型,交易对方,商品,收/支,金额(元),支付方式,当前状态,交易单号\n"
            "2026-12-02 12:00:00,商户消费,示例餐厅,午市套餐,支出,¥32.00,零钱,支付成功,WX001\n"
        )
        wtxs = parse_wechat_csv_text(wechat_csv)
        self.assertEqual(len(wtxs), 1)
        self.assertEqual(wtxs[0].account_key, "wechat_wallet")
        self.assertEqual(wtxs[0].amount, Decimal("32.00"))


class TestReconcilerAndStore(unittest.TestCase):
    def test_all_matching_passes_and_resolutions(self) -> None:
        rules = {
            "date_window_days": 3,
            "amount_tolerance": "0.01",
            "amount_mismatch_max_diff": "5.00",
            "amount_mismatch_max_ratio": "0.15",
            "self_refund_window_days": 14,
            "ignore_rules": [
                {"id": "tiny_ref", "enabled": True, "kinds": ["refund"], "max_amount": "0.10"},
                {"id": "bal_adj", "enabled": True, "side": "qianji_only", "keyword_any": ["平账"]},
            ],
        }
        ext_txs = [
            _tx("e_exact", "cmb_mail", "credit_1234", "expense", date(2026, 11, 1), "50.00", "午餐"),
            _tx("e_wrong", "cmb_mail", "credit_1234", "expense", date(2026, 11, 2), "299.00", "示例服装"),
            _tx("e_mis", "cmb_mail", "credit_1234", "expense", date(2026, 11, 3), "48.00", "交通卡充值"),
            _tx("e_sr1", "cmb_mail", "credit_1234", "expense", date(2026, 11, 4), "29.35", "网购商品"),
            _tx("e_sr2", "cmb_mail", "credit_1234", "refund", date(2026, 11, 5), "29.35", "网购商品"),
            _tx("e_tiny", "cmb_mail", "credit_1234", "refund", date(2026, 11, 6), "0.06", "外卖退差"),
            _tx("e_miss", "cmb_mail", "credit_1234", "expense", date(2026, 11, 7), "88.00", "超市购物"),
        ]
        qj_txs = [
            _tx("q_exact", "qianji", "A_CREDIT", "expense", date(2026, 11, 1), "50.00", "午餐", bill_type=0),
            _tx("q_wrong", "qianji", "A_OTHER", "expense", date(2026, 11, 2), "299.00", "示例服装", bill_type=0),
            _tx("q_mis", "qianji", "A_CREDIT", "expense", date(2026, 11, 3), "50.00", "充值交通卡", bill_type=0),
            _tx("q_adj", "qianji", "A_CREDIT", "expense", date(2026, 11, 8), "12.00", "平账", bill_type=0),
            _tx("q_cut", "qianji", "A_CREDIT", "expense", date(2026, 11, 15), "28.80", "快餐", bill_type=0),
        ]
        next_pool = [
            _tx("e_next", "cmb_mail", "credit_1234", "expense", date(2026, 11, 15), "28.80", "快餐店"),
        ]

        res = audit_account_period(
            account_id="cmb_credit_1234",
            account_label="招行信用卡",
            period_label="2026-11",
            external_account_key="credit_1234",
            qianji_asset_id="A_CREDIT",
            qianji_asset_name="招商银行信用卡",
            is_credit=True,
            ext_txs=ext_txs,
            all_qianji_txs=qj_txs,
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 15),
            rules_cfg=rules,
            resolutions={},
            next_cycle_ext_txs=next_pool,
        )

        by_status = {s: len(res.by_status(s)) for s in ("matched", "wrong_account", "amount_mismatch", "self_refunded", "next_cycle", "cmb_only", "qianji_only")}
        self.assertEqual(by_status["matched"], 1)
        self.assertEqual(by_status["wrong_account"], 1)
        self.assertEqual(by_status["amount_mismatch"], 1)
        self.assertEqual(by_status["self_refunded"], 1)
        self.assertEqual(by_status["next_cycle"], 1)

        open_items = res.open_anomalies()
        self.assertEqual(len(open_items), 3)
        for it in open_items:
            self.assertNotIn("--confirm", it.suggested_fix_cmd)

        with tempfile.TemporaryDirectory() as td:
            store = LedgerStore(Path(td) / "ledger.db")
            store.replace_adapter_transactions("cmb_mail", "daily", ext_txs)
            loaded = store.load_transactions(adapter="cmb_mail")
            self.assertEqual(len(loaded), len(ext_txs))

            for it in open_items:
                store.upsert_resolution(it.issue_id, "ignore", "tested")
            res2 = audit_account_period(
                account_id="cmb_credit_1234",
                account_label="招行信用卡",
                period_label="2026-11",
                external_account_key="credit_1234",
                qianji_asset_id="A_CREDIT",
                qianji_asset_name="招商银行信用卡",
                is_credit=True,
                ext_txs=ext_txs,
                all_qianji_txs=qj_txs,
                start_date=date(2026, 11, 1),
                end_date=date(2026, 11, 15),
                rules_cfg=rules,
                resolutions=store.load_resolutions(),
                next_cycle_ext_txs=next_pool,
            )
            self.assertEqual(len(res2.open_anomalies()), 0)

    def test_parse_daily_credit_balance_and_reconcile(self) -> None:
        html = """
        <div>尊敬的客户，截至昨日最后一笔交易，您的额度和积分信息如下：</div>
        <div>可用额度</div><div>￥10,000.00</div>
        <div>2026/12/14 您的消费明细如下：</div>
        <div>09:00:00</div><div>CNY 10.00</div><div>尾号1234 消费 示例商户</div>
        """
        snap = parse_daily_credit_balance(html, email_rowid=9001, credit_limit=Decimal("20000.00"))
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap.account_key, "credit_1234")
        self.assertEqual(snap.as_of_date, date(2026, 12, 14))
        self.assertEqual(snap.available_limit, Decimal("10000.00"))
        self.assertEqual(snap.balance, Decimal("-10000.00"))

        qj_snap = BalanceSnapshot(
            adapter="qianji",
            account_key="A_CC",
            as_of_date=date(2026, 12, 21),
            as_of_time=None,
            balance=Decimal("-10177.48"),
            source_detail="qianji_cloud",
        )
        qj_txs = [
            _tx("q1", "qianji", "A_CC", "expense", date(2026, 12, 16), "100.00", "午餐", bill_type=0),
            _tx("q2", "qianji", "A_CC", "refund", date(2026, 12, 17), "22.52", "退款", bill_type=20),
        ]
        res = check_account_balance("cc", "招行信用卡", "A_CC", "招商银行信用卡", snap, qj_snap, qj_txs)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res.qianji_as_of_balance, Decimal("-10100.00"))
        self.assertEqual(res.gap, Decimal("100.00"))
        self.assertFalse(res.is_balanced)

        debit_snap = BalanceSnapshot(
            adapter="cmb_mail",
            account_key="debit_5678",
            as_of_date=date(2026, 12, 1),
            as_of_time=None,
            balance=Decimal("2000.00"),
            source_detail="debit_notice",
        )
        qj_debit = BalanceSnapshot(
            adapter="qianji",
            account_key="A_DB",
            as_of_date=date(2026, 12, 21),
            as_of_time=None,
            balance=Decimal("2200.00"),
            source_detail="qianji_cloud",
        )
        qj_db_txs = [_tx("q3", "qianji", "A_DB", "income", date(2026, 12, 4), "200.00", "入账", bill_type=1)]
        res2 = check_account_balance("db", "招行储蓄卡", "A_DB", "招行储蓄卡", debit_snap, qj_debit, qj_db_txs)
        self.assertIsNotNone(res2)
        assert res2 is not None
        self.assertTrue(res2.is_balanced)
        self.assertEqual(res2.gap, Decimal("0.00"))

    def test_extract_alipay_zip_to_inbox(self) -> None:
        csv_bytes = (
            "交易时间,交易分类,交易对方,商品说明,收/支,金额,收/付款方式,交易状态,交易订单号\n"
            "2026-12-20 10:00:00,餐饮美食,示例咖啡,拿铁,支出,9.90,余额宝,交易成功,ALI999\n"
        ).encode("utf-8-sig")
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "alipay.zip"
            inbox = Path(td) / "inbox"
            with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("alipay_record_20261220.csv", csv_bytes)
            out = extract_alipay_zip_to_inbox(zpath, inbox)
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0].name, "alipay_record_20261220.csv")
            parsed = parse_alipay_csv_text(out[0].read_text(encoding="utf-8-sig"))
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0].amount, Decimal("9.90"))


if __name__ == "__main__":
    unittest.main()
