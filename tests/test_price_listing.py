"""Prices on Saudi store listings (production run 755e194ad2fd, E11 shubra.online).

The store draws the riyal sign as an SVG, so the page text had bare numbers: no figure, no offer, no Saudi signal.
The page was labelled «supporting» for prices with nothing usable, and the reviewer rightly rejected the prices the
agent copied from it. These tests replay a trimmed copy of that page."""
import asyncio
from pathlib import Path

from app import tools
from app.research import extract as rx
from app.research import manager as M
from app.research import relevance as rel

HTML = (Path(__file__).parent / "fixtures_shubra_cold_coffee_listing.html").read_text(encoding="utf-8")
URL = "https://shubra.online/%D8%A7%D9%84%D9%82%D9%87%D9%88%D8%A9-%D8%A7%D9%84%D8%A8%D8%A7%D8%B1%D8%AF%D8%A9"
TOPIC = rel.Topic({"ar": "قهوة باردة معلبة", "en": ""}, {"ar": "السعودية", "en": "Saudi Arabia", "iso": "SAU"},
                  ["competitors", "prices", "demand"])


def read(html=HTML):
    async def fake(url, timeout=20.0):
        return {"ok": True, "error": None, "status": 200, "url": url, "ctype": "text/html; charset=utf-8",
                "charset": "utf-8", "body": html.encode(), "truncated": False, "headers": {}}
    orig = tools.fetch_raw
    tools.fetch_raw = fake
    try:
        return asyncio.run(tools.read_url(URL, main_text=False))
    finally:
        tools.fetch_raw = orig


def test_the_riyal_icon_is_text_and_the_listing_has_offers():
    rd = read()
    assert "10.50 ر.س" in rd["text"]
    names = {(o["name"], o["price"]) for o in rd["offers"]}
    assert ("ستاربكس كراميل قزاز 250 مل", "10.50") in names and ("آيس كوفي لونا كابتشينو 240 مل", "4.51") in names
    assert all(o["currency"] == "SAR" and o["from"] == "listing" for o in rd["offers"])


def test_the_listing_is_direct_price_evidence_for_the_saudi_study():
    rd = read()
    v = rel.assess(TOPIC, "prices", URL, rd["title"], rd["text"], offers=rd["offers"], figures=M.figures(rd["text"], ["قهوة"]))
    assert v["label"] == "direct", v
    assert v["signals"]["target"] > 0 and v["signals"]["offers"] >= 4


def test_without_the_fix_the_same_page_has_nothing_usable():
    bare = HTML.replace('<svg class="riyal-svg"', '<svg class="x"').replace("#riyal-symbol", "#x")
    rd = read(bare)
    assert rd["offers"] == [] and "ر.س" not in rd["text"]
    v = rel.assess(TOPIC, "prices", URL, rd["title"], rd["text"], offers=rd["offers"])
    assert v["label"] not in rel.USABLE or v["signals"]["offers"] == 0


def test_numbers_without_a_currency_are_not_offers():
    assert rx.listing_offers("ستاربكس كراميل قزاز 250 مل\n10.50\nإضافة للسلة") == []
    assert rx.listing_offers("إضافة للسلة\n10.50 ر.س") == []  # a button is not a product name
    assert rx.listing_offers("عبوة 250 مل\nالسعر: 7 ريال")[0]["price"] == "7"


def test_an_icon_that_wraps_the_price_keeps_the_price():
    html = '<span class="riyal-price">12.00</span><i class="icon-sar"></i>'
    out = rx.currency_marks(html)
    assert "12.00" in out and out.count("ر.س") == 1
    assert rx.currency_marks("السعر 9 \u20c1") == "السعر 9  ر.س "


def test_a_city_names_the_market():
    t = rel.signals(TOPIC, "https://shop.example.com/x", "قهوة", "متجر شبرا الطائف")
    assert t["target"] >= 1


def test_a_repeated_category_label_is_not_the_product_name():
    """pricemymeal.com: every item carries its section label («Cold Coffee») between its name and its price."""
    from app.research.extract import listing_offers
    text = ("☕ Hot Coffee \n\n ☕ Grande Caffè Latte 🔥 Popular ℹ \n Hot Coffee\n\n ر.س 16.50 \n\n"
            " ☕ Venti Pike Place ℹ \n Hot Coffee\n\n ر.س 10.44 \n\n ☕ Grande Americano ℹ \n Hot Coffee\n\n ر.س 13.47 \n\n"
            " 🧊 Cold Coffee \n\n 🧊 Venti Cold Brew 🔥 Popular ℹ \n Cold Coffee\n\n ر.س 15.89 \n\n"
            " 🧊 Grande Iced Americano ℹ \n Cold Coffee\n\n ر.س 14.38 \n\n 🧊 Grande Iced White Mocha ℹ \n Cold Coffee\n\n ر.س 19.53 \n")
    got = {o["name"]: o["price"] for o in listing_offers(text)}
    assert got == {"Grande Caffè Latte": "16.50", "Venti Pike Place": "10.44", "Grande Americano": "13.47",
                   "Venti Cold Brew": "15.89", "Grande Iced Americano": "14.38", "Grande Iced White Mocha": "19.53"}


def test_inline_card_name_then_price():
    """carrefourksa.com renders each product card as one line: «name SAR 5.25» (read through the browser worker)."""
    from app.research import extract as rx
    t = ("السعر\nSAR 1 - 194\nلونا قهوة بارده موكا 240 مل SAR 5.25\n200ml اليوم 10:00 ص\n"
         "أضف إلى السلة SAR 3.00\nStarbucks cold brew 12.50 ر.س\n")
    offs = rx.listing_offers(t)
    assert [(o["name"], o["price"], o["currency"]) for o in offs] == [
        ("لونا قهوة بارده موكا 240 مل", "5.25", "SAR"), ("Starbucks cold brew", "12.50", "SAR")]


AMAZON_CARDS = """<div data-asin="B0TEST0001" data-component-type="s-search-result" class="s-result-item">
<h2 aria-label="قهوة موكا مثلجة بسعة 240 مل من لونا"><span>قهوة موكا مثلجة بسعة 240 مل من لونا</span></h2>
<span>3.2 من 5 نجوم</span><span class="a-price"><span class="a-offscreen">&rlm;4.50 ريال</span></span></div>
<div data-asin="B0TEST0002" data-component-type="s-search-result" class="s-result-item">
<h2><a href="/x/dp/B0TEST0002"><span>كوفيك قهوة مثلجة دوبل شوت</span></a></h2>
<span class="a-offscreen">سعر القائمه: &rlm;19.51 ريال</span><span class="a-offscreen">&rlm;17.95 ريال</span></div>
<div data-asin="B0TEST0003" data-component-type="s-search-result"><h2><span>منتج بلا سعر</span></h2>
<span>عرض خيارات الشراء</span></div>"""


def test_amazon_search_cards():
    from app.research import extract as rx
    offs = rx.card_offers(AMAZON_CARDS, "https://www.amazon.sa/s?k=x")
    assert [(o["name"], o["price"], o["url"]) for o in offs] == [
        ("قهوة موكا مثلجة بسعة 240 مل من لونا", "4.50", "https://www.amazon.sa/dp/B0TEST0001"),
        ("كوفيك قهوة مثلجة دوبل شوت", "17.95", "https://www.amazon.sa/dp/B0TEST0002")]  # list price skipped
