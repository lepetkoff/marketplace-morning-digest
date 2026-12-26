from __future__ import annotations

import unittest
from pathlib import Path

from digest import (
    DEFAULT_CSV,
    analyze_catalog,
    load_csv,
    render_deterministic_digest,
    verify_llm_digest,
)


class TestMorningDigest(unittest.TestCase):
    def test_sample_csv_signals_are_accurate(self) -> None:
        rows = load_csv(Path(DEFAULT_CSV))
        report_date, totals, flagged, healthy = analyze_catalog(rows)

        self.assertEqual(report_date, '08.10')
        self.assertEqual(totals['total_skus'], 12)
        flagged_codes = {x.sku for x in flagged}
        healthy_codes = {x.sku for x in healthy}

        # Ровно 5 заложенных проблемных кейсов и 7 здоровых товаров без ложного шума
        self.assertEqual(flagged_codes, {'MUG-12', 'CANDLE-07', 'DIFFUSER-11', 'PAN-04', 'TOWEL-03'})
        self.assertEqual(len(healthy_codes), 7)

        by_code = {x.sku: x for x in flagged}
        self.assertEqual(by_code['MUG-12'].severity, 'CRITICAL')
        self.assertLess(by_code['MUG-12'].stock_days, 2.0)
        self.assertEqual(by_code['CANDLE-07'].severity, 'CRITICAL')
        self.assertGreater(by_code['CANDLE-07'].last_drr_pct, 100.0)
        self.assertLessEqual(by_code['DIFFUSER-11'].orders_change_pct, -50.0)

    def test_llm_guardrail_catches_missing_or_hallucinated_skus(self) -> None:
        rows = load_csv(Path(DEFAULT_CSV))
        _, totals, flagged, healthy = analyze_catalog(rows)

        valid_text = render_deterministic_digest(totals, flagged, healthy)
        ok, reason = verify_llm_digest(valid_text, flagged, healthy)
        self.assertTrue(ok, reason)

        # Если LLM «забыла» один из проблемных товаров — проверка обязана отклонить черновик
        missing_sku_text = valid_text.replace('MUG-12', 'UNKNOWN')
        ok_missing, _ = verify_llm_digest(missing_sku_text, flagged, healthy)
        self.assertFalse(ok_missing)

        # Если LLM приписала тревогу здоровому товару LAMP-01 — проверка тоже отклоняет
        hallucinated_text = valid_text + '\nСрочно проверить LAMP-01!'
        ok_hallucinated, _ = verify_llm_digest(hallucinated_text, flagged, healthy)
        self.assertFalse(ok_hallucinated)


if __name__ == '__main__':
    unittest.main()
