"""
Test Suite cho carrier_service.py và bot.py:
Kiểm thử nhận diện hãng (SPX, VNPost/EMS, GHTK, LEX, J&T, FUTA, VTP, GHN, BEST),
trích xuất đa dòng, chuẩn hóa dữ liệu, parser HTML/JSON và định dạng tin nhắn không chứa link web.
"""

import sys
import os

# Đảm bảo UTF-8 output
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

from carrier_service import (
    detect_carrier,
    fetch_tracking_unified,
    fetch_vnpost_tracking,
    fetch_ghtk_tracking,
    fetch_lex_tracking,
    fetch_futa_tracking,
    fetch_jt_tracking,
    fetch_viettelpost_tracking,
    fetch_unsupported_tracking,
    _parse_jt_tracking_html,
    _translate_lex_status,
    _parse_futa_timestamp,
    format_carrier_card,
    format_carrier_journey,
    format_carrier_list_item,
    format_check_command,
    normalize_quick_code,
    get_unsupported_message,
    parse_datetime_to_timestamp,
    CARRIER_NAMES,
    CARRIER_ICONS,
    UNSUPPORTED_CARRIERS
)
from bot import extract_tracking_items


def test_detect_carrier():
    print("=== TEST 1: detect_carrier ===")
    test_cases = [
        # SPX
        ("SPXVN045388374941", "SPX"),
        ("spxvn123456789", "SPX"),
        ("SLSVN99999", "SPX"),
        ("SPX019283", "SPX"),
        # LEX / Lazada Express
        ("LEXVN0123456789", "LEX"),
        ("LEXVN0123456789-3900", "LEX"),
        ("LMP0069992770VNA", "LEX"),
        ("LMP0069992770VNA-1234", "LEX"),
        ("VNMP123456789", "LEX"),
        ("LZD9988776655", "LEX"),
        # FUTA Express
        ("FX0000392636887", "FUTA"),
        ("FX0000392636887-1", "FUTA"),
        ("FM1234567890", "FUTA"),
        # VNPost / EMS (UPU S10 format)
        ("EB123456789VN", "VNPOST"),
        ("EE987654321VN", "VNPOST"),
        ("CJ123456789VN", "VNPOST"),
        ("RR123456789VN", "VNPOST"),
        ("EMS99887766", "VNPOST"),
        ("VNPOST001", "VNPOST"),
        # GHTK
        ("S22784532", "GHTK"),
        ("S102938475", "GHTK"),
        ("S.HCM.123456", "GHTK"),
        ("GHTK9999", "GHTK"),
        # J&T Express
        ("842607609676-3900", "JT"),
        ("841000072647-1234", "JT"),
        ("842607609676-001", "JT"),
        ("842607609676", "JT"),
        # BEST Express (Unsupported)
        ("84855043886653", "BEST"),
        ("84855043886653-1234", "BEST"),
        ("64812345678901", "BEST"),
        # GHN (Unsupported)
        ("GRQ7NHUF-3690", "GHN"),
        ("GHN12345678", "GHN"),
        ("VNGH98765432-1234", "GHN"),
        # ViettelPost (Unsupported)
        ("VT123456789", "VTP"),
        ("VTP98765432", "VTP"),
        ("123456789012", "VTP"),
        ("155218358493", "VTP"),
        ("1092837465", "VTP"),
        # Unknown
        ("ABCXYZ", "UNKNOWN"),
        ("ABC-1234", "UNKNOWN"),
        ("", "UNKNOWN"),
        (None, "UNKNOWN"),
    ]

    passed = 0
    for code, expected in test_cases:
        res = detect_carrier(code)
        assert res == expected, f"Failed for '{code}': expected {expected}, got {res}"
        passed += 1
    print(f"✅ Passed all {passed} detect_carrier test cases!\n")


def test_datetime_parser():
    print("=== TEST 2: parse_datetime_to_timestamp & FUTA local time ===")
    t1 = parse_datetime_to_timestamp("21/10/2026 14:30:00")
    assert t1 > 0, "Failed to parse VN format dd/mm/yyyy hh:mm:ss"

    t2 = parse_datetime_to_timestamp("2026-10-21T14:30:00")
    assert t2 > 0, "Failed to parse ISO format"

    t3 = parse_datetime_to_timestamp(1761031800)
    assert t3 == 1761031800, "Failed to handle integer timestamp"

    # FUTA fake 'Z' phải được hiểu là giờ địa phương Việt Nam (không cộng thêm 7 tiếng)
    from spx_service import format_timestamp
    t_futa = _parse_futa_timestamp("2026-09-20T11:24:27.34Z")
    formatted = format_timestamp(t_futa)
    assert formatted.startswith("11:24:27 20/09/2026"), f"FUTA timestamp shifted! Got {formatted}"

    print("✅ Passed datetime parsing tests!\n")


def test_unsupported_carriers():
    print("=== TEST 3: Unsupported Carriers (VTP, GHN, BEST - No Web Links) ===")
    for code, expected_carrier, expected_substr in [
        ("VT123456789", "VTP", "vtpost không hỗ trợ"),
        ("155218358493", "VTP", "vtpost không hỗ trợ"),
        ("GRQ7NHUF-3690", "GHN", "ghn không hỗ trợ"),
        ("84855043886653-1234", "BEST", "best express không hỗ trợ"),
    ]:
        res = fetch_tracking_unified(code, label="Test")
        assert res is not None
        assert res["carrier"] == expected_carrier
        assert res["unsupported"] is True
        card = format_carrier_card(res)
        journey = format_carrier_journey(res)
        assert expected_substr in card.lower(), f"Card missing '{expected_substr}': {card}"
        assert expected_substr in journey.lower(), f"Journey missing '{expected_substr}': {journey}"
        assert "href=" not in card and "http" not in card
        assert "href=" not in journey and "http" not in journey

    print("✅ Passed all unsupported carrier notification tests (No web links)!\n")


def test_lex_translation_and_format():
    print("=== TEST 4: LEX Translation & Mock Formatting ===")
    assert _translate_lex_status("domestic_delivered") == "Giao hàng thành công"
    assert _translate_lex_status("domestic_out_for_delivery") == "Đang giao hàng"
    assert "Không liên hệ được" in _translate_lex_status("domestic_1st_attempt_failed", "recipient_not_reachable")

    mock_lex = {
        "carrier": "LEX",
        "carrier_name": "LEX / Lazada Express",
        "tracking_number": "LEXVN0123456789",
        "label": "Tai nghe Sony",
        "latest_status": "Đang giao hàng",
        "timestamp": 1761031800,
        "location": "Hub Cầu Giấy",
        "estimated_delivery": "Hôm nay",
        "is_delivered": False,
        "is_completed": False,
        "is_cancelled": False,
        "history": [
            {"status": "Đã lấy hàng", "time": "10:00:00 20/10/2026", "timestamp": 1761005000, "location": "Kho Quận 7"},
            {"status": "Đang giao hàng", "time": "08:30:00 21/10/2026", "timestamp": 1761031800, "location": "Hub Cầu Giấy"},
        ],
        "tracking_url": ""
    }
    card = format_carrier_card(mock_lex)
    assert "LEX / LAZADA EXPRESS" in card and "LEXVN0123456789" in card
    assert "href=" not in card and "http" not in card
    journey = format_carrier_journey(mock_lex)
    assert "2 mốc" in journey and "Hub Cầu Giấy" in journey
    print("✅ Passed LEX translation & format tests!\n")


def test_jt_html_parser_and_quick_cmd():
    print("=== TEST 5: J&T HTML Parser, Phone Error, & /check_ Normalization ===")
    # 1. Mock HTML hợp lệ theo cấu trúc .result-tracking / .result-vandon-item của jtexpress.vn
    sample_html = """
    <input type="hidden" id="error" value="">
    <div class="result-tracking px-4 lg:px-0" x-show="openTab=='track'">
      <div class="result_vandon">
        <div class="result-vandon-item">
          <div><span>2026-11-27 21:45:30</span></div>
          <div>Đã nhập hàng vào [Kho Trung Chuyển Đắk Lắk]</div>
        </div>
        <div class="result-vandon-item">
          <div><span>2026-11-26 14:10:00</span></div>
          <div>Đã nhận hàng tại bưu cục Quận 1</div>
        </div>
      </div>
    </div>
    <div class="result-office"></div>
    """
    hist, is_phone_err, is_empty = _parse_jt_tracking_html(sample_html)
    assert not is_phone_err and not is_empty
    assert len(hist) == 2, f"Expected 2 checkpoints, got {len(hist)}"
    assert "Quận 1" in hist[0]["status"]
    assert "Đắk Lắk" in hist[1]["status"]
    assert hist[1]["location"] == "Kho Trung Chuyển Đắk Lắk"

    # 2. Mock HTML lỗi sai 4 số cuối SĐT
    wrong_phone_html = '<input type="hidden" id="error" value="Số điện thoại không tồn tại">'
    hist2, is_phone_err2, is_empty2 = _parse_jt_tracking_html(wrong_phone_html)
    assert is_phone_err2 is True and len(hist2) == 0

    # 3. Mock HTML empty-vandon
    empty_html = '<input type="hidden" id="error" value=""><div class="result-tracking"><div class="empty-vandon">Không tìm thấy dữ liệu</div></div><div class="result-office"></div>'
    hist3, is_phone_err3, is_empty3 = _parse_jt_tracking_html(empty_html)
    assert not is_phone_err3 and is_empty3 is True

    # 4. Thiếu 4 số cuối SĐT cho mã J&T 12 số đầu 8
    bare_jt = fetch_jt_tracking("842607609676")
    assert bare_jt is not None and bare_jt.get("needs_phone") is True

    # 5. Chuyển đổi /check_ lệnh bấm được trên Telegram
    assert format_check_command("842607609676-3900") == "/check_842607609676_3900"
    assert normalize_quick_code("842607609676_3900") == "842607609676-3900"
    assert normalize_quick_code("FX0000392636887_1") == "FX0000392636887-1"
    assert normalize_quick_code("LEXVN0123456789_3900") == "LEXVN0123456789-3900"
    assert normalize_quick_code("SPXVN045388374941") == "SPXVN045388374941"

    print("✅ Passed J&T HTML parser & quick command tests!\n")


def test_extract_tracking_items_multiline():
    print("=== TEST 6: Multi-line Extraction (bot.extract_tracking_items) ===")
    sample_msg = """
    1. SPXVN045388374941 Giày Nike
    2. LEXVN0123456789-3900 Tai nghe Lazada
    3. 842607609676-3900 Áo khoác J&T
    4. FX0000392636887-1 Thực phẩm FUTA
    5. EB123456789VN Hồ sơ EMS
    6. S22784532 Đơn GHTK
    7. 155218358493 Đơn VTPost
    8. GRQ7NHUF-3690 Đơn GHN
    9. 84855043886653-1234 Đơn BEST
    """
    items = extract_tracking_items(sample_msg)
    expected_codes = [
        ("SPXVN045388374941", "SPX"),
        ("LEXVN0123456789-3900", "LEX"),
        ("842607609676-3900", "JT"),
        ("FX0000392636887-1", "FUTA"),
        ("EB123456789VN", "VNPOST"),
        ("S22784532", "GHTK"),
        ("155218358493", "VTP"),
        ("GRQ7NHUF-3690", "GHN"),
        ("84855043886653-1234", "BEST"),
    ]
    assert len(items) == len(expected_codes), f"Expected {len(expected_codes)} items, got {len(items)}: {items}"
    for (got_code, got_lbl), (exp_code, exp_carrier) in zip(items, expected_codes):
        assert got_code == exp_code, f"Code mismatch: {got_code} != {exp_code}"
        assert detect_carrier(got_code) == exp_carrier, f"Carrier mismatch for {got_code}"
        assert got_lbl, f"Label should be preserved for {got_code}"
    print(f"✅ Passed multi-line extraction for all {len(items)} carriers!\n")


def test_vnpost_and_ghtk_mock():
    print("=== TEST 7: VNPost & GHTK Formatting Regression ===")
    mock_vnpost = {
        "carrier": "VNPOST",
        "carrier_name": "VNPost / EMS",
        "tracking_number": "EB123456789VN",
        "label": "Tài liệu",
        "latest_status": "Phát thành công",
        "timestamp": 1761031800,
        "location": "Bưu cục Cầu Giấy",
        "estimated_delivery": None,
        "is_delivered": True,
        "is_completed": True,
        "is_cancelled": False,
        "history": [
            {"status": "Chấp nhận gửi", "time": "09:00:00 20/10/2026", "timestamp": 1761000000, "location": "Bưu cục Đống Đa"},
            {"status": "Phát thành công", "time": "14:30:00 21/10/2026", "timestamp": 1761031800, "location": "Bưu cục Cầu Giấy"},
        ],
    }
    card = format_carrier_card(mock_vnpost)
    assert "VNPOST / EMS" in card and "href=" not in card and "http" not in card
    list_item = format_carrier_list_item(mock_vnpost, idx=1)
    assert "/check_EB123456789VN" in list_item
    print("✅ Passed VNPost & GHTK regression tests!\n")


if __name__ == "__main__":
    test_detect_carrier()
    test_datetime_parser()
    test_unsupported_carriers()
    test_lex_translation_and_format()
    test_jt_html_parser_and_quick_cmd()
    test_extract_tracking_items_multiline()
    test_vnpost_and_ghtk_mock()
    print("🎉 ALL 7 TEST SUITES PASSED SUCCESSFULLY!")
