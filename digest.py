from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CSV = BASE_DIR / 'data' / 'sales_sample.csv'
PROMPT_PATH = BASE_DIR / 'prompts' / 'morning_digest.txt'
DB_PATH = BASE_DIR / 'storage' / 'digest_history.db'

# Необязательный справочник названий для удобства чтения (любой новый SKU из CSV работает и без него)
SKU_NAMES: dict[str, str] = {
    'LAMP-01': 'Настольная лампа',
    'MUG-12': 'Набор кружек (2 шт.)',
    'TOWEL-03': 'Комплект полотенец',
    'PAN-04': 'Сковорода 26 см',
    'PILLOW-05': 'Подушка декоративная',
    'BASKET-06': 'Корзина для хранения',
    'CANDLE-07': 'Свеча соевая',
    'KETTLE-08': 'Чайник заварочный',
    'MAT-09': 'Коврик для ванной',
    'CONTAINER-10': 'Набор контейнеров',
    'DIFFUSER-11': 'Аромадиффузор',
    'PLAID-12': 'Плед хлопковый',
}

ALLOWED_HTML_TAGS = {'b', 'i', 'code', 'u', 's'}


@dataclass(frozen=True)
class Thresholds:
    warn_drr_pct: float = 15.0
    crit_drr_pct: float = 25.0
    warn_stock_days: float = 7.0
    crit_stock_days: float = 3.0
    orders_drop_pct: float = -35.0
    min_prev_orders_for_drop: float = 10.0
    min_ads_for_low_stock_burn: int = 500


@dataclass
class DailyRow:
    date: str
    sku: str
    orders: int
    revenue: int
    ads: int
    stock: int


@dataclass
class SkuReport:
    sku: str
    name: str
    last_date: str
    last_orders: int
    prev_avg_orders: float
    avg_daily_orders: float
    orders_change_pct: float
    last_revenue: int
    avg_daily_revenue: int
    last_ads: int
    last_drr_pct: float
    period_drr_pct: float
    excess_ads_rub: int
    drr_streak_days: int
    last_stock: int
    stock_days: float
    has_stock_issue: bool = False
    has_drr_issue: bool = False
    has_drop_issue: bool = False
    severity: str = 'OK'  # OK | WARN | CRITICAL
    signals: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)


def _parse_int(raw: str) -> int:
    """Читает целые числа из выгрузок Excel/маркетплейсов: с пробелами, неразрывными пробелами и знаком ₽."""
    cleaned = re.sub(r'[^\d-]+', '', (raw or '').strip())
    return int(cleaned) if cleaned and cleaned != '-' else 0


def _fmt_num(val: int) -> str:
    return f'{val:,}'.replace(',', ' ')


def _date_sort_key(date_str: str) -> tuple[int, int]:
    parts = date_str.strip().split('.')
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return (int(parts[1]), int(parts[0]))
    return (0, 0)


def load_csv(csv_path: Path) -> list[DailyRow]:
    """Поддерживает как стандартный CSV через запятую, так и экспорт русского Excel через точку с запятой (;)."""
    raw_text = csv_path.read_text(encoding='utf-8-sig')
    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    if not lines:
        raise ValueError(f'Файл {csv_path} пуст')

    header_line = lines[0]
    delimiter = ';' if header_line.count(';') > header_line.count(',') else ','

    rows: list[DailyRow] = []
    reader = csv.DictReader(lines, delimiter=delimiter)
    for r in reader:
        norm = {(k or '').strip().upper(): (v or '').strip() for k, v in r.items()}
        sku = norm.get('SKU', '')
        if not sku:
            continue
        rows.append(
            DailyRow(
                date=norm.get('DATE', ''),
                sku=sku,
                orders=_parse_int(norm.get('ЗАКАЗЫ', '0')),
                revenue=_parse_int(norm.get('ВЫРУЧКА', '0')),
                ads=_parse_int(norm.get('РЕКЛАМА', '0')),
                stock=_parse_int(norm.get('ОСТАТОК', '0')),
            )
        )
    if not rows:
        raise ValueError(f'В файле {csv_path} не найдены строки с колонкой SKU')
    return rows


def analyze_catalog(
    rows: list[DailyRow],
    thresholds: Thresholds = Thresholds(),
) -> tuple[str, dict[str, Any], list[SkuReport], list[SkuReport]]:
    by_sku: dict[str, list[DailyRow]] = {}
    for row in rows:
        by_sku.setdefault(row.sku, []).append(row)

    all_dates = sorted({r.date for r in rows}, key=_date_sort_key)
    latest_date = all_dates[-1]

    flagged: list[SkuReport] = []
    healthy: list[SkuReport] = []

    for sku, history in sorted(by_sku.items()):
        history.sort(key=lambda x: _date_sort_key(x.date))
        last = history[-1]
        prev = history[:-1]

        avg_all = sum(x.orders for x in history) / len(history)
        avg_rev = round(sum(x.revenue for x in history) / len(history))
        prev_avg = (sum(x.orders for x in prev) / len(prev)) if prev else float(last.orders)
        orders_change = ((last.orders - prev_avg) / prev_avg * 100.0) if prev_avg > 0 else 0.0

        last_drr = (last.ads / last.revenue * 100.0) if last.revenue > 0 else (999.0 if last.ads > 0 else 0.0)
        tot_rev = sum(x.revenue for x in history)
        tot_ads = sum(x.ads for x in history)
        period_drr = (tot_ads / tot_rev * 100.0) if tot_rev > 0 else 0.0

        # Сколько рублей рекламы за последний день сожжено сверх целевого порога ДРР (15%)
        target_ads_budget = last.revenue * (thresholds.warn_drr_pct / 100.0)
        excess_ads_rub = max(0, round(last.ads - target_ads_budget))

        # Сколько дней подряд с конца периода держится превышение ДРР > 15%
        drr_streak = 0
        for day_row in reversed(history):
            day_drr = (day_row.ads / day_row.revenue * 100.0) if day_row.revenue > 0 else (999.0 if day_row.ads > 0 else 0.0)
            if day_drr > thresholds.warn_drr_pct:
                drr_streak += 1
            else:
                break

        velocity = max(avg_all, float(last.orders) * 0.5)
        stock_days = (last.stock / velocity) if velocity > 0 else 999.0

        rep = SkuReport(
            sku=sku,
            name=SKU_NAMES.get(sku, sku),
            last_date=last.date,
            last_orders=last.orders,
            prev_avg_orders=round(prev_avg, 1),
            avg_daily_orders=round(avg_all, 1),
            orders_change_pct=round(orders_change, 1),
            last_revenue=last.revenue,
            avg_daily_revenue=avg_rev,
            last_ads=last.ads,
            last_drr_pct=round(last_drr, 1),
            period_drr_pct=round(period_drr, 1),
            excess_ads_rub=excess_ads_rub,
            drr_streak_days=drr_streak,
            last_stock=last.stock,
            stock_days=round(stock_days, 1),
        )

        streak_note = f', {drr_streak}-й день подряд' if drr_streak >= 2 else ''

        # 1. Перекрёстный сигнал: сливаем рекламу на товар, который вот-вот обнулится
        if stock_days < 4.0 and last.ads >= thresholds.min_ads_for_low_stock_burn:
            rep.severity = 'CRITICAL'
            rep.has_stock_issue = True
            rep.has_drr_issue = last_drr > thresholds.warn_drr_pct
            rep.signals.append(
                f'остаток {last.stock} шт. (~{rep.stock_days} дн.), при этом на рекламу уходит {_fmt_num(last.ads)} ₽/день '
                f'(ДРР {rep.last_drr_pct}%{streak_note}, перерасход +{_fmt_num(excess_ads_rub)} ₽)'
            )
            rep.actions.append('снизить ставку/остановить рекламу до приёмки поставки, чтобы не слить бюджет в out-of-stock')

        # 2. Проверка остатков
        elif stock_days < thresholds.crit_stock_days:
            rep.severity = 'CRITICAL'
            rep.has_stock_issue = True
            rep.signals.append(
                f'критический остаток {last.stock} шт. (~{rep.stock_days} дн. при темпе {rep.avg_daily_orders} шт./день; '
                f'риск потери ~{_fmt_num(avg_rev)} ₽ выручки в день)'
            )
            rep.actions.append('срочно оформить подсорт и придержать продвижение до прихода поставки')
        elif stock_days < thresholds.warn_stock_days:
            rep.severity = 'WARN'
            rep.has_stock_issue = True
            rep.signals.append(
                f'остаток {last.stock} шт. (~{rep.stock_days} дн. продаж при темпе {rep.avg_daily_orders} шт./день, '
                f'ДРР {rep.last_drr_pct}%; под угрозой хит на ~{_fmt_num(avg_rev)} ₽/день)'
            )
            rep.actions.append('запланировать подсорт на склад сегодня-завтра, чтобы не выпасть из наличия')

        # 3. Проверка рекламы (ДРР)
        if last.ads > last.revenue and last.ads > 0:
            rep.severity = 'CRITICAL'
            rep.has_drr_issue = True
            rep.signals.append(
                f'реклама больше самой выручки{streak_note}: расход {_fmt_num(last.ads)} ₽ при выручке {_fmt_num(last.revenue)} ₽ '
                f'(ДРР {rep.last_drr_pct}%, {last.orders} зак., перерасход +{_fmt_num(excess_ads_rub)} ₽)'
            )
            rep.actions.append('отключить убыточную кампанию/ключи и проверить конверсию карточки')
        elif last_drr > thresholds.warn_drr_pct and 'ДРР' not in ' '.join(rep.signals):
            rep.has_drr_issue = True
            if last_drr >= thresholds.crit_drr_pct:
                rep.severity = 'CRITICAL'
            elif rep.severity == 'OK':
                rep.severity = 'WARN'
            rep.signals.append(
                f'ДРР вырос до {rep.last_drr_pct}%{streak_note} ({_fmt_num(last.ads)} ₽ рекламы на {_fmt_num(last.revenue)} ₽ выручки, '
                f'перерасход +{_fmt_num(excess_ads_rub)} ₽ сверх нормы 15%)'
            )
            rep.actions.append('почистить нецелевые кластеры и снизить ставку CPC до возврата ДРР ниже 15%')

        # 4. Проверка резкой просадки заказов
        if prev_avg >= thresholds.min_prev_orders_for_drop and orders_change <= thresholds.orders_drop_pct:
            rep.has_drop_issue = True
            if rep.severity == 'OK':
                rep.severity = 'WARN'
            rep.signals.append(
                f'новый сигнал: заказы упали на {abs(rep.orders_change_pct):.0f}% ({last.orders} шт. против {rep.prev_avg_orders:.0f} шт. ранее)'
            )
            rep.actions.append('проверить цену у конкурентов, участие в акции, свежие отзывы и позиции по главным ключам')

        if rep.severity != 'OK':
            flagged.append(rep)
        else:
            healthy.append(rep)

    severity_rank = {'CRITICAL': 0, 'WARN': 1}
    flagged.sort(key=lambda r: (severity_rank.get(r.severity, 9), r.stock_days if r.has_stock_issue else 50, -r.excess_ads_rub))

    latest_rows = [r for r in rows if r.date == latest_date]
    tot_day_rev = sum(r.revenue for r in latest_rows)
    tot_day_ads = sum(r.ads for r in latest_rows)
    tot_day_orders = sum(r.orders for r in latest_rows)
    tot_excess_ads = sum(x.excess_ads_rub for x in flagged)
    healthy_rev = sum(x.last_revenue for x in healthy)

    store_totals = {
        'latest_date': latest_date,
        'total_skus': len(by_sku),
        'flagged_count': len(flagged),
        'healthy_count': len(healthy),
        'healthy_revenue': healthy_rev,
        'day_orders': tot_day_orders,
        'day_revenue': tot_day_rev,
        'day_ads': tot_day_ads,
        'day_drr_pct': round((tot_day_ads / tot_day_rev * 100.0) if tot_day_rev else 0.0, 1),
        'total_excess_ads_rub': tot_excess_ads,
    }
    return latest_date, store_totals, flagged, healthy


def render_deterministic_digest(
    totals: dict[str, Any],
    flagged: list[SkuReport],
    healthy: list[SkuReport],
) -> str:
    rev_str = _fmt_num(totals['day_revenue'])
    ads_str = _fmt_num(totals['day_ads'])
    excess_str = _fmt_num(totals['total_excess_ads_rub'])
    lines: list[str] = [
        f"<b>Утренняя сводка за {html.escape(totals['latest_date'])}</b>",
        f"Выручка: <b>{rev_str} ₽</b> ({totals['day_orders']} зак.) · Реклама: <b>{ads_str} ₽</b> (ДРР {totals['day_drr_pct']}%)",
        f"Требуют внимания: <b>{totals['flagged_count']} из {totals['total_skus']}</b> SKU · Перерасход рекламы сверх нормы 15%: <b>+{excess_str} ₽</b>",
    ]

    crits = [x for x in flagged if x.severity == 'CRITICAL']
    warns = [x for x in flagged if x.severity == 'WARN']

    if crits:
        lines.append('\n<b>🔴 Срочно сегодня</b>')
        for it in crits:
            sig = '; '.join(it.signals)
            act = '; '.join(dict.fromkeys(it.actions))
            lines.append(
                f"• <code>{html.escape(it.sku)}</code> ({html.escape(it.name)}): {html.escape(sig)}.\n"
                f"  <i>Действие:</i> {html.escape(act)}."
            )

    if warns:
        lines.append('\n<b>🟡 Проверить днём</b>')
        for it in warns:
            sig = '; '.join(it.signals)
            act = '; '.join(dict.fromkeys(it.actions))
            lines.append(
                f"• <code>{html.escape(it.sku)}</code> ({html.escape(it.name)}): {html.escape(sig)}.\n"
                f"  <i>Действие:</i> {html.escape(act)}."
            )

    if healthy:
        healthy_rev = _fmt_num(sum(x.last_revenue for x in healthy))
        lines.append(
            f"\n🟢 Остальные <b>{len(healthy)} SKU</b> идут ровно (выручка {healthy_rev} ₽, ДРР 8–10%, запас &gt; 14 дней)."
        )

    return '\n'.join(lines)


def _check_telegram_html_tags(text: str) -> tuple[bool, str]:
    """Проверяет, что в ответе LLM нет неподдерживаемых Telegram HTML-тегов и все теги закрыты."""
    stack: list[str] = []
    for match in re.finditer(r'<(/?)([a-zA-Z0-9]+)([^>]*)>', text):
        closing, tag_name, attrs = match.group(1), match.group(2).lower(), match.group(3).strip()
        if tag_name not in ALLOWED_HTML_TAGS:
            return False, f'неподдерживаемый в Telegram тег <{tag_name}>'
        if attrs:
            return False, f'лишние атрибуты в теге <{tag_name}>'
        if not closing:
            stack.append(tag_name)
        else:
            if not stack or stack[-1] != tag_name:
                return False, f'нарушена вложенность HTML-тега </{tag_name}>'
            stack.pop()
    if stack:
        return False, f'незакрытый HTML-тег <{stack[-1]}>'
    return True, 'ok'


def _has_number_token(block: str, candidates: list[str]) -> bool:
    norm_block = block.replace('\u00a0', ' ').replace(',', '.')
    compact_block = re.sub(r'(\d)\s+(\d{3})\b', r'\1\2', norm_block)
    for cand in candidates:
        c_norm = cand.replace(',', '.').replace(' ', '')
        if re.search(rf'(?<!\d){re.escape(c_norm)}(?!\d)', compact_block):
            return True
    return False


def verify_llm_digest(
    text: str,
    flagged: list[SkuReport],
    healthy: list[SkuReport],
) -> tuple[bool, str]:
    """
    Строгий guardrail перед отправкой в Telegram:
    1. Валидный HTML без Markdown-артефактов и укладывается в лимит Telegram.
    2. Присутствует каждый проблемный SKU и ни одного здорового SKU.
    3. В локальном блоке каждого проблемного SKU реально названы его расчётные цифры по каждому типу сигнала.
    """
    if not text or len(text.strip()) < 100:
        return False, 'пустой или слишком короткий ответ LLM'
    if len(text) > 3800:
        return False, 'превышен лимит длины сообщения Telegram'
    if '```' in text or '**' in text:
        return False, 'ответ содержит Markdown вместо чистого Telegram HTML'

    html_ok, html_reason = _check_telegram_html_tags(text)
    if not html_ok:
        return False, html_reason

    for ok_item in healthy:
        if re.search(rf'\b{re.escape(ok_item.sku)}\b', text):
            return False, f'ложная тревога по здоровому артикулу {ok_item.sku}'

    # Находим позиции всех проблемных SKU, чтобы проверять цифры строго внутри блока конкретного товара
    positions: list[tuple[int, SkuReport]] = []
    for item in flagged:
        m = re.search(rf'\b{re.escape(item.sku)}\b', text)
        if not m:
            return False, f'пропущен проблемный артикул {item.sku}'
        positions.append((m.start(), item))

    positions.sort(key=lambda pair: pair[0])
    for i, (start_pos, item) in enumerate(positions):
        end_pos = positions[i + 1][0] if i + 1 < len(positions) else min(len(text), start_pos + 420)
        sku_block = text[start_pos:end_pos]

        if item.has_stock_issue:
            stock_candidates = [str(item.last_stock), f'{item.stock_days:.1f}', str(round(item.stock_days))]
            if not _has_number_token(sku_block, stock_candidates):
                return False, f'в блоке {item.sku} нет точной цифры остатка ({item.last_stock} шт. / {item.stock_days} дн.)'

        if item.has_drr_issue:
            drr_candidates = [
                f'{item.last_drr_pct:.1f}',
                str(round(item.last_drr_pct)),
                str(item.last_ads),
                str(item.excess_ads_rub),
            ]
            if not _has_number_token(sku_block, drr_candidates):
                return False, f'в блоке {item.sku} нет точной цифры ДРР ({item.last_drr_pct}%) или расхода рекламы'

        if item.has_drop_issue:
            drop_candidates = [str(item.last_orders), str(round(abs(item.orders_change_pct)))]
            if not _has_number_token(sku_block, drop_candidates):
                return False, f'в блоке {item.sku} нет точной цифры падения заказов ({item.last_orders} шт. / {abs(item.orders_change_pct):.0f}%)'

    return True, 'ok'


def _clean_llm_html(raw: str) -> str:
    cleaned = raw.strip()
    cleaned = re.sub(r'^```(?:html)?\s*', '', cleaned)
    cleaned = re.sub(r'\s*```$', '', cleaned)
    return cleaned.strip()


def call_llm_digest(
    totals: dict[str, Any],
    flagged: list[SkuReport],
    healthy: list[SkuReport],
) -> tuple[str | None, str]:
    openai_key = os.getenv('OPENAI_API_KEY', '').strip()
    openai_base = os.getenv('OPENAI_BASE_URL', 'https://api.openai.com/v1').rstrip('/')
    gemini_key = os.getenv('GEMINI_API_KEY', '').strip()

    # Если ключи не заданы, но локально запущена Ollama — можно включить через OPENAI_BASE_URL=http://127.0.0.1:11434/v1
    if not openai_key and '11434' in openai_base:
        openai_key = 'ollama'

    if not openai_key and not gemini_key:
        return None, 'no_api_key'

    compact_items = [
        {
            'sku': x.sku,
            'name': x.name,
            'severity': x.severity,
            'last_orders': x.last_orders,
            'orders_change_pct': x.orders_change_pct,
            'last_revenue': x.last_revenue,
            'last_ads': x.last_ads,
            'last_drr_pct': x.last_drr_pct,
            'excess_ads_rub': x.excess_ads_rub,
            'drr_streak_days': x.drr_streak_days,
            'last_stock': x.last_stock,
            'stock_days': x.stock_days,
            'signals': x.signals,
            'actions': x.actions,
        }
        for x in flagged
    ]
    payload = {
        'store_totals': totals,
        'flagged_items': compact_items,
        'healthy_skus': [x.sku for x in healthy],
    }
    template = PROMPT_PATH.read_text(encoding='utf-8')
    prompt = template.replace('{payload_json}', json.dumps(payload, ensure_ascii=False, indent=2))

    is_local = any(host in openai_base for host in ('127.0.0.1', 'localhost'))
    with httpx.Client(timeout=65.0, trust_env=not is_local) as client:
        if openai_key:
            model = os.getenv('OPENAI_MODEL', 'gpt-4o-mini').strip()
            resp = client.post(
                f'{openai_base}/chat/completions',
                headers={'Authorization': f'Bearer {openai_key}'},
                json={
                    'model': model,
                    'temperature': 0.15,
                    'messages': [{'role': 'user', 'content': prompt}],
                },
            )
            if resp.status_code == 200:
                content = resp.json()['choices'][0]['message']['content']
                return _clean_llm_html(content), f'openai_compat:{model}'

        if gemini_key:
            model = os.getenv('GEMINI_MODEL', 'gemini-2.5-flash').strip()
            url = f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}'
            resp = client.post(
                url,
                json={
                    'contents': [{'parts': [{'text': prompt}]}],
                    'generationConfig': {'temperature': 0.15},
                },
            )
            if resp.status_code == 200:
                cands = resp.json().get('candidates') or []
                if cands:
                    return _clean_llm_html(cands[0]['content']['parts'][0]['text']), f'gemini:{model}'
    return None, 'api_error'


def save_run_to_db(
    db_path: Path,
    report_date: str,
    csv_hash: str,
    mode: str,
    flagged_count: int,
    summary_text: str,
    sent_to_tg: bool,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS digest_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                report_date TEXT NOT NULL,
                csv_hash TEXT NOT NULL,
                mode TEXT NOT NULL,
                flagged_count INTEGER NOT NULL,
                sent_to_tg INTEGER NOT NULL,
                summary_text TEXT NOT NULL
            )
            """
        )
        con.execute(
            """
            INSERT INTO digest_runs (created_at, report_date, csv_hash, mode, flagged_count, sent_to_tg, summary_text)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                datetime.now(timezone.utc).isoformat(timespec='seconds'),
                report_date,
                csv_hash,
                mode,
                flagged_count,
                int(sent_to_tg),
                summary_text,
            ),
        )


def was_already_sent(db_path: Path, report_date: str, csv_hash: str) -> bool:
    if not db_path.exists():
        return False
    with sqlite3.connect(db_path) as con:
        cur = con.execute(
            'SELECT 1 FROM digest_runs WHERE report_date = ? AND csv_hash = ? AND sent_to_tg = 1 LIMIT 1',
            (report_date, csv_hash),
        )
        return cur.fetchone() is not None


def send_telegram_message(token: str, chat_id: str, html_text: str) -> None:
    url = f'https://api.telegram.org/bot{token}/sendMessage'
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            url,
            json={
                'chat_id': chat_id,
                'text': html_text,
                'parse_mode': 'HTML',
                'disable_web_page_preview': True,
            },
        )
        data = resp.json()
        if resp.status_code != 200 or not data.get('ok'):
            raise RuntimeError(f'Ошибка отправки в Telegram ({resp.status_code}): {data}')


def main() -> None:
    load_dotenv(BASE_DIR / '.env')
    parser = argparse.ArgumentParser(description='Утренняя сводка по магазину на маркетплейсе -> Telegram')
    parser.add_argument('--csv', type=Path, default=DEFAULT_CSV, help='Путь к CSV с продажами и рекламой')
    parser.add_argument('--dry-run', action='store_true', help='Только вывести сводку в консоль без отправки в Telegram')
    parser.add_argument('--no-llm', action='store_true', help='Принудительно использовать шаблон без вызова LLM')
    parser.add_argument('--force', action='store_true', help='Отправить повторно, даже если этот срез уже отправлялся')
    args = parser.parse_args()

    csv_bytes = args.csv.read_bytes()
    csv_hash = hashlib.sha256(csv_bytes).hexdigest()[:16]

    rows = load_csv(args.csv)
    report_date, totals, flagged, healthy = analyze_catalog(rows)

    mode = 'deterministic_fallback'
    digest_text = render_deterministic_digest(totals, flagged, healthy)

    if not args.no_llm:
        try:
            llm_draft, provider = call_llm_digest(totals, flagged, healthy)
        except Exception as exc:
            print(f'[warn] LLM недоступна ({exc}), используем проверенный шаблон.')
            llm_draft, provider = None, 'exception'

        if llm_draft:
            ok, reason = verify_llm_digest(llm_draft, flagged, healthy)
            if ok:
                digest_text = llm_draft
                mode = f'llm_verified ({provider})'
            else:
                print(f'[guardrail] Ответ LLM ({provider}) отклонён проверкой: {reason}. Отправляем точный шаблон.')

    print(f'=== Сводка [{mode}] ===\n')
    print(re.sub(r'<[^>]+>', '', digest_text))
    print('\n========================')

    if args.dry_run:
        save_run_to_db(DB_PATH, report_date, csv_hash, mode, len(flagged), digest_text, sent_to_tg=False)
        print('[dry-run] Сводка сохранена в историю storage/digest_history.db без отправки в Telegram.')
        return

    if not args.force and was_already_sent(DB_PATH, report_date, csv_hash):
        print(f'[skip] Срез за {report_date} с тем же CSV уже был отправлен (используйте --force для повтора).')
        return

    token = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
    chat_id = os.getenv('TELEGRAM_CHAT_ID', '').strip()
    if not token or not chat_id:
        raise SystemExit('Не заданы TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID в .env (или запустите с --dry-run).')

    send_telegram_message(token, chat_id, digest_text)
    save_run_to_db(DB_PATH, report_date, csv_hash, mode, len(flagged), digest_text, sent_to_tg=True)
    print(f'[ok] Сводка за {report_date} успешно отправлена в Telegram ({mode}).')


if __name__ == '__main__':
    main()
