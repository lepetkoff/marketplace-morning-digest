from __future__ import annotations

import tempfile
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
    def test_sample_csv_signals_and_rub_losses(self) -> None:
        rows = load_csv(Path(DEFAULT_CSV))
        report_date, totals, flagged, healthy = analyze_catalog(rows)

        self.assertEqual(report_date, '08.10')
        self.assertEqual(totals['total_skus'], 12)
        flagged_codes = {x.sku for x in flagged}

        # Ровно 5 проблемных SKU и 7 спокойных без ложного шума
        self.assertEqual(flagged_codes, {'MUG-12', 'CANDLE-07', 'DIFFUSER-11', 'PAN-04', 'TOWEL-03'})
        self.assertEqual(len(healthy), 7)
        self.assertGreater(totals['total_excess_ads_rub'], 3000)

        by_code = {x.sku: x for x in flagged}
        # MUG-12: перекрёстный сигнал + 3 дня подряд высокий ДРР
        self.assertEqual(by_code['MUG-12'].severity, 'CRITICAL')
        self.assertLess(by_code['MUG-12'].stock_days, 2.0)
        self.assertEqual(by_code['MUG-12'].drr_streak_days, 3)

        # CANDLE-07: реклама превышает выручку 3-й день
        self.assertEqual(by_code['CANDLE-07'].severity, 'CRITICAL')
        self.assertGreater(by_code['CANDLE-07'].last_drr_pct, 100.0)
        self.assertEqual(by_code['CANDLE-07'].drr_streak_days, 3)

        # DIFFUSER-11: резкий обвал именно в последний день (streak ДРР = 1)
        self.assertLessEqual(by_code['DIFFUSER-11'].orders_change_pct, -50.0)
        self.assertEqual(by_code['DIFFUSER-11'].drr_streak_days, 1)

    def test_windowed_guardrail_catches_swapped_numbers_and_bad_html(self) -> None:
        rows = load_csv(Path(DEFAULT_CSV))
        _, totals, flagged, healthy = analyze_catalog(rows)

        valid_text = render_deterministic_digest(totals, flagged, healthy)
        ok, reason = verify_llm_digest(valid_text, flagged, healthy)
        self.assertTrue(ok, reason)

        # 1. Пропущен проблемный артикул
        ok_missing, _ = verify_llm_digest(valid_text.replace('MUG-12', 'UNKNOWN'), flagged, healthy)
        self.assertFalse(ok_missing)

        # 2. Ложная тревога по здоровому артикулу LAMP-01
        ok_hallucinated, _ = verify_llm_digest(valid_text + '\nПроверить LAMP-01', flagged, healthy)
        self.assertFalse(ok_hallucinated)

        # 3. Искажена цифра ДРР внутри конкретного блока PAN-04 (20.7% -> 9.0%, реклама 4 650 -> 900, перерасход 1 275 -> 0)
        corrupted_pan = (
            valid_text
            .replace('20.7%', '9.0%')
            .replace('4 650', '900')
            .replace('+1 275', '+0')
        )
        ok_wrong_num, reason_num = verify_llm_digest(corrupted_pan, flagged, healthy)
        self.assertFalse(ok_wrong_num)
        self.assertIn('PAN-04', reason_num)

        # 4. Битый HTML или Markdown-звёздочки, которые ломают Telegram parse_mode=HTML
        ok_md, _ = verify_llm_digest(valid_text + '\n**жирный**', flagged, healthy)
        self.assertFalse(ok_md)
        ok_unclosed, _ = verify_llm_digest('<b>незакрытый тег ' + valid_text, flagged, healthy)
        self.assertFalse(ok_unclosed)

    def test_russian_excel_semicolon_csv_and_zero_revenue_edge_case(self) -> None:
        semicolon_csv = (
            '\ufeffDATE;SKU;ЗАКАЗЫ;ВЫРУЧКА;РЕКЛАМА;ОСТАТОК\n'
            '08.10;TEST-ZERO;0;0 ₽;850 ₽;45\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'excel_export.csv'
            p.write_text(semicolon_csv, encoding='utf-8')
            rows = load_csv(p)
            self.assertEqual(len(rows), 1)
            _, _, flagged, _ = analyze_catalog(rows)
            self.assertEqual(len(flagged), 1)
            self.assertEqual(flagged[0].severity, 'CRITICAL')
            self.assertEqual(flagged[0].excess_ads_rub, 850)


if __name__ == '__main__':
    unittest.main()
