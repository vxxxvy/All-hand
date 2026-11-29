"""Gate v4: defects seen in production run f33279c76e41 (texts are the readings' stored excerpts and figures)."""
from datetime import date

from app.research import relevance as rel

TODAY = date(2026, 11, 30)
SAU = {"ar": "السعودية", "en": "Saudi Arabia", "iso": "SAU"}
T = rel.Topic({"ar": "قهوة باردة معلبة", "en": "canned cold coffee"}, SAU,
              ["prices", "demand", "channels", "costs", "competitors", "market_size"], TODAY)


def test_place_names_match_whole_words_only():
    rx = rel._place_rx(rel.TARGET_PLACES["SAU"])
    hits = rx.findall(rel.norm("تجده عند الخبراء ذوي الخبرة، ويمكنه ذلك"))
    assert hits == []  # «تجده» is not Jeddah, «الخبراء/الخبرة» are not Khobar
    hits = rx.findall(rel.norm("في جدة وبالرياض وللسعوديين والخبر"))
    assert len(hits) == 4


def test_prices_in_another_countrys_currency_are_not_target_prices():
    # vetogate.com (E19): cold and hot drink prices in Egyptian pounds was labelled "direct" for Saudi prices.
    figs = ["25 جنيه، 1.9 لتر زجاجة مشروب غازي بسعر 19",
            "سجلت كرتونة مياه طبيعية تحتوي على 12 زجاجة وزن 1.5 لتر من سعر 54 جنيه"]
    v = rel.assess(T, "prices", "https://www.vetogate.com/4941222",
                   "لأولياء أمور الناجحين في الثانوية العامة، تعرف على أسعار المشروبات الباردة والساخنة في المحلات",
                   "تقدم في السطور التالية أسعار العصائر الطبيعية والمعلبة والمشروبات الباردة والقهوة الباردة "
                   "سريعة التحضير. " + " ".join(figs), figures=figs, published="2023-07-31")
    assert v["label"] == "irrelevant", v


def test_a_vietnamese_article_is_not_made_saudi_by_the_word_expertise():
    # vietnam.vn (E10): «الخبرة» normalised to «الخبره» matched Khobar, so Vietnam did not dominate.
    text = ("تتعاون شركة القهوة في فيتنام مع مجتمعات الأقليات في هانوي. أسر تعتمد بشكل أساسي على الخبرة. "
            "وتساهم القنوات الإلكترونية بنحو 50% من إجمالي الإيرادات عبر التوزيع والتجزئة في فيتنام.")
    v = rel.assess(T, "channels", "https://www.vietnam.vn/ar/doanh-nghiep", "تتعاون الشركات مع مجتمعات الأقليات",
                   text, figures=["وتساهم القنوات الإلكترونية بنحو 50% من إجمالي الإيرادات"])
    assert v["signals"]["target"] == 0 and v["label"] == "irrelevant", v


def test_menu_prices_are_not_demand_figures():
    # ksarestaurantmenus.com (E11): a Saudi café menu was "direct" for demand because it had figures.
    figs = ["منيو عنوان القهوة 2026 يحتوي على 30+ صنف بأسعار تبدأ من 7 ريال وحتى 23 ريال",
            "الخيار الاقتصادي الذكي: قهوة اليوم (13 ريال)"]
    text = "منيو عنوان القهوة الجديد في السعودية، مشروبات القهوة الباردة والساخنة. " + " ".join(figs)
    args = ("https://www.ksarestaurantmenus.com/2025/04/address-cafe-menu-ksa.html",
            "منيو عنوان القهوة الجديد 2026 بالاسعار", text)
    assert rel.assess(T, "demand", *args, figures=figs)["label"] == "insufficient"
    assert rel.assess(T, "prices", *args, figures=figs)["label"] in rel.USABLE  # still Saudi price evidence


def test_price_offers_alone_are_not_demand_evidence():
    offers = [{"name": "ستاربكس كراميل قزاز 250 مل", "price": "10.50", "currency": "SAR"}]
    text = "القهوة الباردة المعلبة في الرياض، الأكثر مبيعًا. ستاربكس كراميل قزاز 250 مل 10.50 ر.س"
    v = rel.assess(T, "demand", "https://shubra.online/cold-coffee", "القهوة الباردة", text, offers=offers)
    assert v["label"] == "insufficient", v
    assert rel.assess(T, "prices", "https://shubra.online/cold-coffee", "القهوة الباردة", text,
                      offers=offers)["label"] == "direct"


def test_figures_with_their_facet_in_the_surrounding_text_still_count():
    text = "بلغ استهلاك القهوة في المملكة 80 ألف طن سنويًا، ويزداد الطلب على القهوة الجاهزة."
    v = rel.assess(T, "demand", "https://www.spa.gov.sa/x", "استهلاك القهوة في المملكة", text,
                   figures=["80 ألف طن سنويًا"])
    assert v["label"] in rel.USABLE
