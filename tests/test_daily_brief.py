from datetime import datetime, timezone
import json
import unittest
from unittest.mock import Mock, patch

import daily_brief as brief


class DailyBriefTests(unittest.TestCase):
    def item(self, title, description="", published="2026-11-07T10:00:00+00:00", source="CNBC"):
        return {
            "id": "n1", "source": source, "title": title, "description": description,
            "published": published, "url": "https://example.com/story",
        }

    def outlook(self, thb_tags=None):
        return [
            {"asset": "USD", "summary": "ข้อมูลค่าเงินดอลลาร์ยังไม่ชัดเจน", "tags": []},
            {"asset": "Gold", "summary": "ข่าวยังไม่ชี้ทิศทางทองคำ", "tags": []},
            {"asset": "THB", "summary": "ดอลลาร์แข็งอาจกดดันเงินบาท", "tags": thb_tags or []},
        ]

    def model_output(self, direction="weaken"):
        return {
            "news": [{"id": "n1", "title_th": "เฟดส่งสัญญาณดอกเบี้ยสูงนาน",
                      "summary_th": "เฟดกังวลแรงกดดันเงินเฟ้อและยังไม่เร่งลดดอกเบี้ย", "tags": [],
                      "thb_impact": {"direction": direction,
                                     "channels": ["usd_fx", "rates"],
                                     "reason_th": "หากดอกเบี้ยสหรัฐสูงนาน อาจหนุนดอลลาร์และกดดันเงินบาท"}}],
            "events": [],
            "outlook": [
                {"asset": "USD", "summary_th": "ดอลลาร์อาจได้แรงหนุนจากดอกเบี้ย", "tags": ["#หนุนดอลลาร์"]},
                {"asset": "Gold", "summary_th": "ต้นทุนถือทองอาจสูงขึ้น", "tags": ["#กดดันทองคำ"]},
                {"asset": "THB", "summary_th": "เงินบาทอาจอ่อนค่าหากดอลลาร์ได้แรงหนุนจากดอกเบี้ย",
                 "tags": [], "thb_impact": {"direction": direction,
                                           "channels": ["usd_fx", "rates"],
                                           "reason_th": "ดอกเบี้ยสหรัฐอาจหนุนดอลลาร์"}},
            ],
        }

    def source_facts(self):
        return {"n1": {"event_th": "เฟดส่งสัญญาณดอกเบี้ยสูงนาน", "event_quote": "Fed signals higher rates",
                       "cause_th": None, "cause_quote": None, "pricing_status": "not_stated", "pricing_quote": None}}

    def analyze(self, generated, news=None):
        payload = {"candidates": [{"content": {"parts": [{"text": json.dumps(generated)}]}}]}
        response = type("Response", (), {"ok": True, "json": lambda self: payload})()
        with (
            patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}),
            patch.object(brief.requests, "post", return_value=response),
            patch.object(brief, "extract_source_facts", return_value=self.source_facts()),
        ):
            return brief.translate_and_analyze(news or [self.item("Fed signals higher rates")], [])

    def test_rss_selection_filters_irrelevant_news(self):
        news = [
            self.item("Dollar gains as gold falls", "The dollar gains and gold falls after the data."),
            self.item("Celebrity announces a new album", "A music release, not related to finance."),
        ]
        result = brief.summarize(news, datetime.now(timezone.utc))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["tags"], ["#กดดันทองคำ", "#หนุนดอลลาร์"])
        self.assertEqual(result[0]["summary"], news[0]["description"])

    def test_gemini_translates_news_and_limits_impact_tags(self):
        news = [self.item("Fed signals higher rates", "Fed sees inflation risks.")]
        generated = self.model_output()
        generated["news"][0]["tags"] = ["#หนุนดอลลาร์", "#unapproved"]
        payload = {"candidates": [{"content": {"parts": [{"text": (
            json.dumps(generated)
        )}]}}]}
        response = type("Response", (), {"ok": True, "json": lambda self: payload})()
        with (
            patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}),
            patch.object(brief.requests, "post", return_value=response) as post,
            patch.object(brief, "extract_source_facts", return_value=self.source_facts()),
        ):
            translated = brief.translate_and_analyze(news, [])
        self.assertEqual(translated["news"][0]["title"], "เฟดส่งสัญญาณดอกเบี้ยสูงนาน")
        self.assertEqual(translated["news"][0]["tags"], ["#หนุนดอลลาร์", "#กดดันเงินบาท", "#บาทอ่อน"])
        self.assertEqual(translated["outlook"][2]["tags"], ["#กดดันเงินบาท", "#บาทอ่อน"])
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "test-key")
        prompt = post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("ไม่จำเป็นต้องมีคำว่า baht ในต้นฉบับ", prompt)
        self.assertIn("เหตุการณ์ → ผู้เล่นที่ได้รับผล → ความต้องการซื้อ/ขาย USD → ผลต่อเงินบาท", prompt)
        self.assertIn("ทองขึ้นมีผลต่อบาทได้สองทาง", prompt)
        self.assertIn("CIP ไม่ใช่เป้าหมาย Spot วันพรุ่งนี้", prompt)

    def test_empty_model_tags_still_produce_explained_per_story_baht_tag(self):
        analysis = self.analyze(self.model_output())
        text = brief.render(**{key: analysis[key] for key in ("events", "outlook")},
                            items=analysis["news"], now=datetime.now(timezone.utc))
        story = text.split("แหล่งข่าว:")[0]
        self.assertIn("#กดดันเงินบาท", story)
        self.assertIn("ผลต่อเงินบาท (ประเมิน)", story)
        self.assertIn("หากดอกเบี้ยสหรัฐสูงนาน", story)
        self.assertNotIn("ข่าวนี้ยังไม่มีข้อมูลชี้ทิศทางเงินบาท", story)

    def test_all_impact_states_have_distinct_tags(self):
        expected = {"strengthen": "#หนุนเงินบาท", "weaken": "#กดดันเงินบาท",
                    "mixed": "#เงินบาทสองทาง", "neutral": "#ผลต่อเงินบาทจำกัด"}
        for direction, tag in expected.items():
            with self.subTest(direction=direction):
                result = self.analyze(self.model_output(direction))
                self.assertIn(tag, result["news"][0]["tags"])
                self.assertIn(tag, result["outlook"][2]["tags"])
                if direction in {"mixed", "neutral"}:
                    self.assertFalse({"#บาทอ่อน", "#บาทแข็ง"} & set(result["news"][0]["tags"]))

    def test_missing_or_unexplained_impact_is_rejected_before_send(self):
        for invalid in (None, {}, {"direction": "weaken", "reason_th": ""},
                        {"direction": "invented", "reason_th": "เหตุผล"}):
            with self.subTest(invalid=invalid):
                generated = self.model_output()
                generated["news"][0]["thb_impact"] = invalid
                with self.assertRaisesRegex(RuntimeError, "THB impact"):
                    self.analyze(generated)

    def test_overall_outlook_is_not_inferred_from_story_or_future_event_tags(self):
        generated = self.model_output()
        generated["outlook"][2]["thb_impact"] = {
            "direction": "mixed", "channels": ["usd_fx", "risk_sentiment"],
            "reason_th": "ดอกเบี้ยกับแรงซื้อสินทรัพย์เสี่ยงอาจหักล้างกัน"}
        result = self.analyze(generated)
        self.assertIn("#บาทอ่อน", result["news"][0]["tags"])
        self.assertEqual(result["outlook"][2]["tags"], ["#เงินบาทสองทาง"])
        rendered = brief.render(result["news"], [], result["outlook"], datetime.now(timezone.utc))
        self.assertIn("#เงินบาทสองทาง", rendered)
        self.assertNotIn("⚪ ยังไม่มีข้อมูลชี้ทิศทางเงินบาท", rendered)

    def test_keyword_hint_cannot_override_neutral_assessment(self):
        news = [self.item("Dollar rises against the yen")]
        news[0]["tags"] = ["#บาทอ่อน"]
        generated = self.model_output("neutral")
        generated["news"][0]["thb_impact"]["channels"].append("carry_trade")
        generated["news"][0]["tags"] = ["#หนุนเงินบาท", "#บาทแข็ง"]
        result = self.analyze(generated, news)
        self.assertEqual(result["news"][0]["tags"], ["#ผลต่อเงินบาทจำกัด"])

    def test_old_baht_and_gold_tag_spellings_are_supported(self):
        self.assertEqual(brief.normalize_tags(["#หนุนบาท", "#หนุนเงินบาท", "#กดดันบาท", "#หนุนทอง"]),
                         ["#หนุนเงินบาท", "#กดดันเงินบาท", "#หนุนทองคำ"])

    def test_policy_news_is_not_crowded_out_by_newer_company_news(self):
        corporate = [dict(self.item("Company raises funds for industrial growth", published="2026-11-17T10:00:00Z"),
                          id=f"c{index}") for index in range(6)]
        policy = self.item("Fed signals interest rates will stay high", published="2026-11-16T20:00:00Z")
        result = brief.summarize([*corporate, policy], datetime.now(timezone.utc))
        self.assertEqual(result[0]["title"], policy["title"])
        self.assertEqual(len(result), 1)

    def test_duplicate_interview_does_not_displace_us_growth_and_gold_news(self):
        def article(title, slug, description="", source="Bloomberg Markets"):
            return dict(self.item(title, description, source=source), url=f"https://example.com/{slug}")

        canada = article("Bank of Canada Too Hawkish as Tariffs Hit", "article",
                         "Eric Lascelles says Canadian interest rates are too high.")
        interview = article("Rates May Be Higher Than Needed", "video",
                            "Eric Lascelles discusses Canadian interest rates.")
        gold = article("Gold Holds Gain After Soft US Jobs Data", "gold")
        jobs = article("ADP National Employment Report: Private-Sector Employment Increased", "jobs", source="ADP")
        jobs_coverage = article("US Companies Added 76,000 Jobs in November, ADP Data Show", "coverage")
        target = article("Citigroup Says S&P 500 to Climb 12% by End of Next Year to 8,300", "target")
        ranked = brief.summarize([canada, interview, gold, jobs, jobs_coverage, target], datetime.now(timezone.utc))
        self.assertEqual([item["url"] for item in ranked], [jobs["url"], gold["url"]])
        self.assertEqual(len(brief.summarize([canada, interview], datetime.now(timezone.utc))), 1)

    def test_us_calendar_keeps_key_low_impact_releases_with_thai_times(self):
        today = datetime(2026, 12, 3, 0, tzinfo=timezone.utc)
        source = [
            {"title": "Unemployment Claims", "country": "USD", "date": "2026-12-03T08:30:00-05:00",
             "impact": "Low", "forecast": "192K", "previous": "189K"},
            {"title": "ISM Services PMI", "country": "USD", "date": "2026-12-03T10:00:00-05:00",
             "impact": "Medium", "forecast": "54.6", "previous": "54.5"},
            {"title": "Natural Gas Storage", "country": "USD", "date": "2026-12-03T10:30:00-05:00", "impact": "Low"},
        ]
        with patch.object(brief.requests, "get", return_value=Mock(**{"json.return_value": source})):
            events = brief.fetch_calendar(today)
        self.assertEqual([event["time"] for event in events], ["20:30", "22:00"])
        self.assertEqual(brief.upcoming_us_event(events, today)["title"], "ISM Services PMI")
        self.assertIn("🟡ต่ำ | 192K | 189K", brief.calendar_table(events))

    def test_market_and_two_scenarios_are_visible_with_core_calendar(self):
        now = datetime(2026, 12, 3, 0, tzinfo=timezone.utc)
        market = {"checked_th": "03/12 07:00", "quotes": {
            symbol: {"value": value, "change_pct": None} for symbol, value in
            {"DXY": 104.85, "GOLD": 3645.69, "US10Y": 5.052, "USDTHB": 34.03}.items()
        }, "us_close": {"Nasdaq": {"date": "2026-12-02", "change_pct": -0.45}}}
        focus = {"title": "ISM Services PMI", "currency": "USD", "time": "22:00", "impact": "Medium",
                 "forecast": "54.6", "previous": "54.5"}
        watch = {"above_th": "ยีลด์อาจขึ้น ดอลลาร์แข็งและกดดันทองกับบาท",
                 "below_th": "ยีลด์อาจลง หนุนทองและเปิดทางให้บาทแข็ง"}
        text, _ = brief.render_brief([], [dict(focus)], self.outlook(["#กดดันเงินบาท", "#หนุนทองคำ", "#กดดันดอลลาร์"]),
                                     now, market, focus, watch)
        for fragment in ("DXY 104.85", "Spot Gold 3,645.69", "US10Y 5.052%", "USD/THB 34.03", "Nasdaq -0.45%",
                         "22:00 น.", "54.6", "สูงกว่าคาด", "ต่ำกว่าคาด", "#กดดันบาท", "#หนุนทอง", "#กดดันดอลลาร์"):
            self.assertIn(fragment, text)

    def test_release_scenarios_connect_yields_and_reverse_for_jobless_claims(self):
        incomplete = {"above_th": "ดอลลาร์จะแข็ง", "below_th": "ดอลลาร์จะอ่อน"}
        pmi = brief.release_scenarios({"title": "ISM Services PMI"}, incomplete)
        claims = brief.release_scenarios({"title": "Unemployment Claims"}, incomplete)
        self.assertIn("US10Y อาจขึ้น", pmi["above_th"])
        self.assertIn("หนุนทอง", pmi["below_th"])
        self.assertEqual(claims["above_th"], pmi["below_th"])
        self.assertEqual(claims["below_th"], pmi["above_th"])

    def japan_source(self):
        return self.item("Japan postpones floating-rate JGB launch",
                         "Investors have already priced in BOJ rate hikes, reducing demand for the hedge.")

    def japan_extraction(self):
        return {"facts": [{"id": "n1", "event_th": "ญี่ปุ่นเลื่อนแผนออกพันธบัตรดอกเบี้ยลอยตัว",
                           "event_quote": "Japan postpones floating-rate JGB launch",
                           "cause_th": "ตลาดรับรู้การขึ้นดอกเบี้ย BOJ แล้ว จึงลดความต้องการป้องกันความเสี่ยง",
                           "cause_quote": "Investors have already priced in BOJ rate hikes, reducing demand for the hedge.",
                           "pricing_status": "priced_in", "pricing_quote": "already priced in BOJ rate hikes"}]}

    def test_priced_in_source_retains_cause_and_attribution(self):
        with patch.object(brief, "call_gemini", return_value=self.japan_extraction()):
            result = brief.extract_source_facts([self.japan_source()])
        self.assertEqual(result["n1"]["pricing_status"], "priced_in")
        self.assertIn("ตลาดรับรู้", result["n1"]["cause_th"])

    def test_extractor_rejects_invented_cause_quote_and_probability(self):
        for field, value in (("cause_quote", "BOJ has ended its hiking cycle"),
                             ("cause_th", "ตลาดรับรู้โอกาสขึ้นดอกเบี้ยถึง 85%"),
                             ("cause_th", "วงจรขึ้นดอกเบี้ย BOJ ใกล้สิ้นสุด")):
            with self.subTest(field=field, value=value):
                generated = self.japan_extraction()
                generated["facts"][0][field] = value
                with patch.object(brief, "call_gemini", return_value=generated):
                    with self.assertRaises(RuntimeError):
                        brief.extract_source_facts([self.japan_source()])

    def test_missing_cause_stays_unknown_instead_of_being_invented(self):
        generated = self.japan_extraction()
        generated["facts"][0].update(cause_th=None, cause_quote=None)
        with patch.object(brief, "call_gemini", return_value=generated):
            result = brief.extract_source_facts([self.japan_source()])
        self.assertIsNone(result["n1"]["cause_th"])

    def test_extraction_can_correct_unsupported_numbers_once(self):
        bad = self.japan_extraction()
        bad["facts"][0]["cause_th"] = "ตลาดรับรู้โอกาสขึ้นดอกเบี้ย 85%"
        with patch.object(brief, "call_gemini", side_effect=[bad, self.japan_extraction()]) as call:
            result = brief.extract_source_facts([self.japan_source()])
        self.assertEqual(call.call_count, 2)
        self.assertNotIn("85", result["n1"]["cause_th"])
        self.assertEqual(call.call_args.kwargs["schema"], brief.FACT_SCHEMA)

    def test_buddhist_year_conversion_is_not_an_invented_number(self):
        brief.validate_fact_numbers("เริ่มปี 2570", "launch in 2027")
        brief.validate_fact_numbers("คงดอกเบี้ยเดือนที่ 3", "hold rates for a third consecutive month")

    def test_ungrounded_headline_is_replaced_with_checked_event(self):
        generated = self.model_output()
        generated["news"][0]["title_th"] = "เฟดเตรียมขึ้นดอกเบี้ย โอกาส 85%"
        result = self.analyze(generated)
        self.assertEqual(result["news"][0]["title"], self.source_facts()["n1"]["event_th"])

    def test_different_source_cause_is_not_replaced_with_priced_in(self):
        news = self.item("Japan delays floating-rate bonds",
                         "Investors expect only a few more interest-rate hikes.", source="Bloomberg Economics")
        extraction = {"facts": [{"id": "n1", "event_th": "ญี่ปุ่นเลื่อนแผนพันธบัตรดอกเบี้ยลอยตัว",
                                 "event_quote": news["title"], "cause_th": "นักลงทุนคาดว่าจะขึ้นดอกเบี้ยอีกไม่กี่ครั้ง",
                                 "cause_quote": news["description"], "pricing_status": "not_stated", "pricing_quote": None}]}
        with patch.object(brief, "call_gemini", return_value=extraction):
            result = brief.extract_source_facts([news])
        self.assertEqual(result["n1"]["pricing_status"], "not_stated")
        self.assertNotIn("รับรู้", result["n1"]["cause_th"])

    def test_few_remaining_hikes_does_not_prove_already_priced_in(self):
        news = self.item("Japan delays floating-rate bond launch", "Investors expect only a few more hikes.")
        extraction = self.japan_extraction()
        extraction["facts"][0].update(event_quote=news["title"], cause_th=None, cause_quote=None,
                                       pricing_quote=news["description"])
        with self.assertRaisesRegex(RuntimeError, "not evidence"):
            brief.validate_source_facts([news], extraction)

    def test_japan_bond_headline_requires_channels_without_boj_keyword(self):
        item = self.item("Japan Said to Delay Floating-Rate Bond Launch Given Weak Demand",
                         "Investors expect only a few more interest-rate hikes.")
        self.assertTrue(brief.is_japan_policy_news(item))
        self.assertFalse(brief.is_japan_policy_news(self.item("Japan curry chain gets a new owner")))

    def test_summary_uses_attributed_facts_instead_of_analysis_stage_rewrite(self):
        facts = self.japan_extraction()["facts"][0]
        generated = self.model_output("mixed")
        generated["news"][0]["summary_th"] = "วงจรขึ้นดอกเบี้ย BOJ ใกล้สิ้นสุด"
        generated["news"][0]["thb_impact"] = {
            "direction": "mixed", "channels": ["usd_fx", "carry_trade", "repatriation"],
            "reason_th": "เยนแข็งอาจกดดอลลาร์และหนุนบาท แต่หากปิด carry trade หรือดึงเงินกลับญี่ปุ่นอาจกดดันบาท"}
        with patch.object(self, "source_facts", return_value={"n1": facts}):
            result = self.analyze(generated, [self.japan_source()])
        self.assertIn("ตลาดรับรู้", result["news"][0]["summary"])
        self.assertNotIn("ใกล้สิ้นสุด", result["news"][0]["summary"])
        self.assertIn("ดึงเงินกลับ", result["news"][0]["thb_impact"]["reason_th"])

    def test_japan_policy_cannot_skip_carry_trade_or_repatriation(self):
        with self.assertRaisesRegex(RuntimeError, "Japan policy news"):
            brief.validate_analysis([self.japan_source()], [], self.source_facts(), self.model_output("neutral"))

    def test_morning_brief_sends_when_japan_channel_review_still_fails_after_retry(self):
        japan = {**self.japan_source(), "id": "n2"}
        news = [self.item("Fed signals higher rates"), japan]
        facts = {**self.source_facts(), "n2": self.japan_extraction()["facts"][0]}
        generated = self.model_output()
        generated["news"].append({**generated["news"][0], "id": "n2", "title_th": "ญี่ปุ่นเลื่อนออกพันธบัตร"})
        market = {"checked_th": None, "quotes": {}, "us_close": {}}

        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(brief, "fetch_news", return_value=news),
            patch.object(brief, "fetch_calendar", return_value=[]),
            patch.object(brief, "fetch_market", return_value=market),
            patch.object(brief, "summarize", return_value=news),
            patch.object(brief, "extract_source_facts", return_value=facts),
            patch.object(brief, "call_gemini", return_value=generated) as model,
            patch.object(brief, "send", return_value={"status": "sent", "message_id": 123}) as send,
        ):
            self.assertEqual(brief.main(), 0)

        self.assertEqual(model.call_count, 2)
        self.assertIn("Japan policy news n2 requires usd_fx", model.call_args.args[0])
        send.assert_called_once()
        text = send.call_args.args[0]
        self.assertIn("เฟดส่งสัญญาณดอกเบี้ยสูงนาน", text)
        self.assertIn("งดแสดงข่าว 1 รายการและบทวิเคราะห์ภาพรวม", text)
        self.assertNotIn("ญี่ปุ่นเลื่อนออกพันธบัตร", text)
        self.assertNotIn("ดอลลาร์อาจได้แรงหนุนจากดอกเบี้ย", text)

    def test_source_only_brief_sends_when_calendar_and_model_are_unavailable(self):
        news = [self.item("Fed signals higher rates", "Fed signals higher rates for longer.")]
        market = {"checked_th": None, "quotes": {}, "us_close": {}}
        acknowledged = {"status": "sent", "message_id": 123}
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(brief, "fetch_news", return_value=news),
            patch.object(brief, "fetch_calendar", side_effect=brief.requests.Timeout),
            patch.object(brief, "fetch_market", return_value=market),
            patch.object(brief, "translate_and_analyze", side_effect=RuntimeError("Invalid calendar translation")),
            patch.object(brief, "send", return_value=acknowledged) as send,
        ):
            self.assertEqual(brief.main(), 0)
        send.assert_called_once()
        text = send.call_args.args[0]
        self.assertIn("Fed signals higher rates for longer.", text)
        self.assertIn("รอบนี้ตรวจสอบปฏิทิน Forex Factory ไม่ได้", text)
        self.assertIn("งดบทวิเคราะห์ที่ตรวจสอบไม่ได้", text)

    def test_all_sources_unavailable_leaves_brief_for_recovery(self):
        market = {"checked_th": None, "quotes": {}, "us_close": {}}
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(brief, "fetch_news", side_effect=RuntimeError("RSS unavailable")),
            patch.object(brief, "fetch_calendar", side_effect=brief.requests.Timeout),
            patch.object(brief, "fetch_market", return_value=market),
            patch.object(brief, "send") as send,
        ):
            self.assertEqual(brief.main(), 1)
        send.assert_not_called()

    def test_directional_impact_requires_a_transmission_channel(self):
        generated = self.model_output()
        generated["news"][0]["thb_impact"]["channels"] = []
        with self.assertRaisesRegex(RuntimeError, "no transmission channel"):
            self.analyze(generated)

    def test_gemini_key_is_required_when_there_are_news_items(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "GEMINI_API_KEY"):
                brief.translate_and_analyze([self.item("Dollar gains")], [])

    def test_conflicting_price_direction_does_not_assign_tag(self):
        result = brief.summarize(
            [self.item("Dollar rises; dollar falls as markets weigh Fed outlook")],
            datetime.now(timezone.utc),
        )
        self.assertEqual(result[0]["tags"], [])

    def test_missing_rss_description_is_disclosed(self):
        result = brief.summarize(
            [self.item("Fed discusses interest rates", source="Fed")],
            datetime.now(timezone.utc),
        )
        self.assertIn("RSS ไม่มีคำอธิบาย", result[0]["summary"])

    def test_render_shows_baht_direction_in_asset_outlook(self):
        item = self.item("Dollar gains")
        item["title"] = "ดอลลาร์แข็งค่าหลังข้อมูลเศรษฐกิจ"
        item["summary"] = "ดอลลาร์แข็งอาจกดดันเงินบาท"
        item["tags"] = ["#บาทอ่อน"]
        text = brief.render(
            [item], [], self.outlook(["#บาทอ่อน"]),
            datetime(2026, 11, 9, 2, tzinfo=timezone.utc),
        )
        self.assertIn("เงินบาท (USD/THB)", text)
        self.assertIn("#บาทอ่อน", text)
        self.assertNotIn("#รอติดตามทิศทางตลาด", text)

    def test_render_discloses_unclear_baht_direction(self):
        text = brief.render(
            [], [], self.outlook(),
            datetime(2026, 11, 9, 2, tzinfo=timezone.utc),
        )
        self.assertIn("ยังไม่มีข้อมูลชี้ทิศทางเงินบาท", text)

    def test_main_wires_news_events_and_outlook_to_render(self):
        analysis = {
            "news": [], "events": [], "outlook": self.outlook(["#บาทแข็ง"]),
        }
        with (
            patch.dict("os.environ", {"DAILY_BRIEF_DRY_RUN": "true"}),
            patch.object(brief, "fetch_news", return_value=[]),
            patch.object(brief, "fetch_calendar", return_value=[]),
            patch.object(brief, "fetch_market", return_value={"checked_th": None, "quotes": {}, "us_close": {}}),
            patch.object(brief, "summarize", return_value=[]),
            patch.object(brief, "translate_and_analyze", return_value=analysis) as translate,
            patch("builtins.print") as print_output,
        ):
            result = brief.main()
        self.assertEqual(result, 0)
        translate.assert_called_once_with([], [], {"checked_th": None, "quotes": {}, "us_close": {}}, None)
        self.assertIn("#บาทแข็ง", print_output.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
