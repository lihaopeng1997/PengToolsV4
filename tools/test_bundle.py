# -*- coding: utf-8 -*-
"""整套同地域「人 + 车 + 企 + 卡」离线模拟测试要素包（不落盘、通过全部校验位）。"""

from __future__ import annotations

import datetime
import random
import re
from typing import Any

from tools.china_regions import all_district_codes
from tools.credit_code import generate_unit_records, validate_code
from tools.id_documents import (
    generate_personal_record,
    validate_resident_id,
)
from tools.vin_generator import (
    generate_vehicle_batch,
    validate_plate,
    validate_vin,
)

# 行政区划前两位 → 机动车号牌简称映射（使投保人身份证省份、车牌、企业注册地保持一致）
_PROVINCE_CODE_TO_PLATE = {
    '11': '京', '12': '津', '13': '冀', '14': '晋', '15': '蒙',
    '21': '辽', '22': '吉', '23': '黑', '31': '沪', '32': '苏',
    '33': '浙', '34': '皖', '35': '闽', '36': '赣', '37': '鲁',
    '41': '豫', '42': '鄂', '43': '湘', '44': '粤', '45': '桂',
    '46': '琼', '50': '渝', '51': '川', '52': '贵', '53': '云',
    '54': '藏', '61': '陕', '62': '甘', '63': '青', '64': '宁',
    '65': '新',
}

_MOCK_BIN_PREFIXES = (
    ('622202', '工商银行借记卡', 19),
    ('622848', '农业银行借记卡', 19),
    ('621700', '建设银行借记卡', 19),
    ('621661', '中国银行借记卡', 19),
    ('622588', '招商银行借记卡', 16),
)


def _luhn_check_digit(body_digits: str) -> str:
    total = 0
    reverse_digits = body_digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 0:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return str((10 - (total % 10)) % 10)


def validate_luhn(card_no: str) -> bool:
    digits = re.sub(r'\s+', '', str(card_no or ''))
    if not re.fullmatch(r'\d{16,19}', digits):
        return False
    return digits[-1] == _luhn_check_digit(digits[:-1])


def generate_mock_bank_card(rng: random.Random | None = None) -> tuple[str, str]:
    """生成通过 Luhn 校验的离线模拟银联借记卡号与行别说明。"""
    r = rng or random.Random()
    bin_prefix, bank_name, length = r.choice(_MOCK_BIN_PREFIXES)
    body_len = length - 1 - len(bin_prefix)
    middle = ''.join(str(r.randint(0, 9)) for _ in range(body_len))
    body = bin_prefix + middle
    return body + _luhn_check_digit(body), bank_name


def generate_test_bundle(
    *,
    area_code: str = '',
    year: int | None = None,
    include_unit: bool = True,
    include_bank_card: bool = True,
) -> dict[str, Any]:
    """一键生成地域一致的个人 + 车辆 + 银行卡 + 企业模拟要素包。"""
    rng = random.Random()
    codes = all_district_codes()
    req_code = str(area_code or '').strip()
    if req_code in codes:
        chosen_area = req_code
    elif req_code:
        prefix_hits = [c for c in codes if c.startswith(req_code[:4])] or [c for c in codes if c.startswith(req_code[:2])]
        chosen_area = rng.choice(prefix_hits) if prefix_hits else rng.choice(codes)
    else:
        chosen_area = rng.choice(codes)
    prov_code = chosen_area[:2]
    plate_prefix = _PROVINCE_CODE_TO_PLATE.get(prov_code, '')

    person = generate_personal_record(
        'resident_id',
        area_code=chosen_area,
        min_age=22,
        max_age=55,
    )
    model_year = year if isinstance(year, int) and 2001 <= year <= 2030 else datetime.date.today().year
    vehicle = generate_vehicle_batch(
        1,
        model_year,
        plate_province=plate_prefix,
    )[0]

    bank_card, bank_name = ('', '')
    if include_bank_card:
        bank_card, bank_name = generate_mock_bank_card(rng)

    unit = {}
    if include_unit:
        unit_rows = generate_unit_records(1, province=prov_code, org_type='11')
        unit = unit_rows[0] if unit_rows else {}

    bundle = {
        'name': str(person.get('name') or ''),
        'id_card': str(person.get('document') or ''),
        'mobile': str(person.get('mobile') or ''),
        'email': str(person.get('email') or ''),
        'address': str(person.get('address') or ''),
        'plate': str(vehicle.get('plate') or ''),
        'vin': str(vehicle.get('vin') or ''),
        'engine_no': str(vehicle.get('engine_no') or ''),
        'vehicle_model': str(vehicle.get('model') or ''),
        'energy': str(vehicle.get('energy') or ''),
        'first_reg': str(vehicle.get('first_reg') or ''),
        'bank_card': bank_card,
        'bank_name': bank_name,
        'company_name': str(unit.get('name') or ''),
        'credit_code': str(unit.get('document') or ''),
        'valid': bool(
            validate_resident_id(person.get('document'))
            and validate_vin(vehicle.get('vin'))
            and validate_plate(vehicle.get('plate'), vehicle.get('energy') or '')
            and (not bank_card or validate_luhn(bank_card))
            and (not unit.get('document') or validate_code(unit.get('document')))
        ),
    }
    return bundle


def bundle_preview_rows(
    bundle: dict[str, Any],
    *,
    include_unit: bool = True,
    include_bank_card: bool = True,
    language: str = 'zh',
) -> list[tuple[str, str]]:
    zh = language == 'zh'
    rows: list[tuple[str, str]] = [
        ('姓名' if zh else 'Name', str(bundle.get('name') or '')),
        ('身份证号' if zh else 'ID Card', str(bundle.get('id_card') or '')),
        ('手机号' if zh else 'Mobile', str(bundle.get('mobile') or '')),
        ('车牌号' if zh else 'Plate', str(bundle.get('plate') or '')),
        ('车架号 VIN' if zh else 'VIN', str(bundle.get('vin') or '')),
        ('发动机号' if zh else 'Engine No.', str(bundle.get('engine_no') or '')),
        ('车型 / 初登' if zh else 'Model / Reg', f"{bundle.get('vehicle_model') or ''} ({bundle.get('first_reg') or ''})".strip()),
    ]
    if include_bank_card and bundle.get('bank_card'):
        rows.append(('银行卡号' if zh else 'Bank Card', str(bundle.get('bank_card') or '')))
    rows.append(('联系地址' if zh else 'Address', str(bundle.get('address') or '')))
    if include_unit and bundle.get('credit_code'):
        rows.append(('企业名称' if zh else 'Company', str(bundle.get('company_name') or '')))
        rows.append(('统一信用代码' if zh else 'USCC', str(bundle.get('credit_code') or '')))
    return rows


def format_test_bundle_text(
    bundle: dict[str, Any],
    *,
    include_unit: bool = False,
    include_bank_card: bool = True,
    language: str = 'zh',
) -> str:
    rows = bundle_preview_rows(
        bundle,
        include_unit=include_unit,
        include_bank_card=include_bank_card,
        language=language,
    )
    return '\n'.join(f'{label}：{val}' if language == 'zh' else f'{label}: {val}' for label, val in rows if val)
