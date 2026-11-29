import unittest
from unittest.mock import patch

from core.inference import PushPredictor, UserProfile, WorkOrder
from core.knowledge import rule_synonyms
from core.nlp import DEVICE_TYPE_DICT, RuleExtractor, TagFusionEngine, TFIDFExtractor


class FaultRulesTests(unittest.TestCase):
    def setUp(self):
        self.rules = RuleExtractor()
        self.fusion = TagFusionEngine()

    def test_train_set_leakage_variants_are_grounded_in_text(self):
        for word in ("漏浆", "滴水", "漏汽", "漏气", "渗漏", "渗水"):
            with self.subTest(word=word):
                tags = self.fusion.fuse(self.rules.extract(f"阀门法兰{word}。", "e"), [])
                self.assertEqual([(t.code, t.span) for t in tags], [("FAULT_LEAKAGE", word)])

    def test_direct_vibration_hit_survives_without_another_source(self):
        tags = self.rules.extract("给水泵振动大。", "e")
        result = self.fusion.fuse(tags, [])
        self.assertEqual([t.code for t in result], ["FAULT_VIBRATION"])
        self.assertAlmostEqual(result[0].confidence, 0.36)

    def test_leakage_aliases_do_not_add_multiple_rule_weights(self):
        tags = self.rules.extract("轴封渗漏，地面已见漏水。", "e")
        result = self.fusion.fuse(tags, [])
        self.assertEqual([t.code for t in result], ["FAULT_LEAKAGE"])
        self.assertAlmostEqual(result[0].confidence, 0.36)

    def test_negated_fault_terms_do_not_appear_in_prediction(self):
        predictor = PushPredictor()
        profile = UserProfile("test", "", [], {}, {}, {}, {}, [])
        order = WorkOrder("e", "给水泵运行正常", "巡检未见明显漏水，无明显振动异常。", "普通")
        result = predictor.predict(order, profile)
        self.assertTrue({"FAULT_LEAKAGE", "FAULT_VIBRATION"}.isdisjoint(t["code"] for t in result["tags"]))

    def test_positive_fault_occurrence_after_negation_is_retained(self):
        tags = self.rules.extract("主泵未见漏水，备用泵法兰漏水。", "e")
        self.assertIn("FAULT_LEAKAGE", {t.code for t in self.fusion.fuse(tags, [])})

    def test_additional_leakage_terms_from_historical_work_orders(self):
        for text, evidence in (("Bb炉B磨煤机拉杆处漏煤。", "漏煤"),
                               ("低加汽侧放空气门内漏。", "内漏")):
            with self.subTest(text=text):
                tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
                self.assertEqual([(t.code, t.span) for t in tags], [("FAULT_LEAKAGE", evidence)])

    def test_direct_parameter_fault_reaches_downstream_with_evidence(self):
        for text, evidence in (("Aa一级吸收塔石膏PH值测点不准。", "测点不准"),
                               ("Cc一级吸收塔石膏浆液pH计不准。", "pH计不准"),
                               ("Cc机低加水位偏差大。", "水位偏差大"),
                               ("Dd机循环水出口母管压力指示不准。", "指示不准")):
            with self.subTest(text=text):
                tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
                self.assertIn(("FAULT_PARAMETER", evidence), {(t.code, t.span) for t in tags})

    def test_negated_parameter_fault_does_not_reach_prediction(self):
        predictor = PushPredictor()
        profile = UserProfile("test", "", [], {}, {}, {}, {}, [])
        order = WorkOrder("e", "流量在线复测", "核对未发现测点不准，也无明显水位偏差大。", "普通")
        result = predictor.predict(order, profile)
        self.assertNotIn("FAULT_PARAMETER", {tag["code"] for tag in result["tags"]})

    def test_electrical_failure_reaches_downstream_only_with_specific_evidence(self):
        cases = (
            ("6kV操显仪电源总开关经常跳闸。", "开关经常跳闸"),
            ("发电机励磁柜不投，励磁开关FMK合不上。", "开关FMK合不上"),
            ("空压机开关一合闸就跳。", "开关一合闸就跳"),
            ("废水泵开关控制回路断线。", "控制回路断线"),
            ("备用电机检修测得绕组绝缘不合格。", "绕组绝缘不合格"),
        )
        for text, evidence in cases:
            with self.subTest(text=text):
                tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
                self.assertIn(("FAULT_ELECTRICAL", evidence), {(t.code, t.span) for t in tags})

    def test_control_signal_faults_and_abnormal_feedback_are_distinct(self):
        cases = (
            ("干除渣液压关断门3A1开到位限位器故障。", "FAULT_CONTROL", "开到位限位器故障"),
            ("辅汽隔离阀就地已关，未收到关到位信号。", "FAULT_CONTROL", "未收到关到位信号"),
            ("联络线保护信号无法复归。", "FAULT_CONTROL", "保护信号无法复归"),
            ("高温过热器减温水调门反馈跳变。", "FAULT_PARAMETER", "反馈跳变"),
            ("清扫链驱动电机反馈频率频繁突降。", "FAULT_PARAMETER", "反馈频率频繁突降"),
        )
        for text, code, evidence in cases:
            with self.subTest(text=text):
                tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
                self.assertEqual([(t.code, t.span) for t in tags if t.category == "fault_type"],
                                 [(code, evidence)])

    def test_routine_switching_checks_and_negated_symptoms_are_not_faults(self):
        predictor = PushPredictor()
        profile = UserProfile("test", "", [], {}, {}, {}, {}, [])
        samples = (
            "计划进行A断路器跳闸试验，B泵接替正常。",
            "A断路器跳闸试验正常。",
            "确认未发现A开关跳闸，未出现2号阀开到位信号丢失。",
            "隔离门开到位信号正常，保护信号已复归。",
            "阀门按指令操作，回传到位信号正确，锅炉低水位联锁停泵。",
            "给水泵检修复测，电机绝缘合格。",
            "模拟6kV开关合不上演练，现场设备运行正常。",
            "本班安排模拟控制故障，现场控制系统正常。",
        )
        for text in samples:
            with self.subTest(text=text):
                result = predictor.predict(WorkOrder("e", text, "", "普通"), profile)
                fault_codes = {t["code"] for t in result["tags"] if t["category"] == "fault_type"}
                self.assertTrue({"FAULT_ELECTRICAL", "FAULT_CONTROL"}.isdisjoint(fault_codes))

    def test_confirmed_wiring_fault_remains_after_a_negated_symptom(self):
        text = "未发现A开关跳闸，但B泵控制回路断线。"
        tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
        self.assertIn(("FAULT_ELECTRICAL", "控制回路断线"), {(t.code, t.span) for t in tags})

    def test_low_oil_level_and_instrument_faults_include_only_observed_evidence(self):
        cases = (
            ("汽机润滑油箱油位低。", "油位低"),
            ("C一次风机油位计显示油位偏低。", "油位偏低"),
            ("B除尘器料位坏点。", "料位坏点"),
            ("循环浆液泵电机绕组温度3显示坏点。", "温度3显示坏点"),
            ("B汽泵入口流量3测点坏。", "测点坏"),
            ("脱硝反应器入口烟气流量测点损坏。", "测点损坏"),
            ("废水调节箱液位变送器损坏。", "变送器损坏"),
        )
        for text, evidence in cases:
            with self.subTest(text=text):
                tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
                self.assertIn(("FAULT_PARAMETER", evidence), {(t.code, t.span) for t in tags})
                self.assertNotIn("FAULT_ELECTRICAL", {t.code for t in tags})

    def test_vibration_wording_includes_amplitude_and_shaft_vibration(self):
        cases = (
            ("B增压风机轴承振动幅度大。", "振动幅度大"),
            ("A送风机振幅偏大。", "振幅偏大"),
            ("给水泵轴振偏高。", "轴振偏高"),
            ("一次风机振动大于允许限值。", "振动大于允许限值"),
        )
        for text, evidence in cases:
            with self.subTest(text=text):
                tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
                self.assertIn(("FAULT_VIBRATION", evidence), {(t.code, t.span) for t in tags})

    def test_alarm_setpoints_and_normal_instrument_checks_do_not_produce_faults(self):
        predictor = PushPredictor()
        profile = UserProfile("test", "", [], {}, {}, {}, {}, [])
        samples = (
            "油箱油位低报警试验正常。",
            "油箱油位低限设置核对正常。",
            "油位低报警设定值核对正确。",
            "巡检未发现B泵油位偏低，未发现C泵出口压力测点损坏。",
            "轴承振动幅度大于前次记录，复测仍在正常范围内。",
            "风机振动大于昨天的读数，仍在运行允许范围内。",
            "复测未发现A风机振幅偏大。",
            "检修模拟压力变送器损坏，仪控测试正常。",
        )
        for text in samples:
            with self.subTest(text=text):
                result = predictor.predict(WorkOrder("e", text, "", "普通"), profile)
                fault_codes = {t["code"] for t in result["tags"] if t["category"] == "fault_type"}
                self.assertTrue({"FAULT_PARAMETER", "FAULT_VIBRATION"}.isdisjoint(fault_codes))


class DeviceRulesTests(unittest.TestCase):
    def setUp(self):
        self.rules = RuleExtractor()
        self.fusion = TagFusionEngine()

    def test_station_service_transformer_aliases_survive_fusion(self):
        with patch.dict(DEVICE_TYPE_DICT, dict(rule_synonyms())):
            for alias in ("启备变", "厂用变压器", "高厂变"):
                with self.subTest(alias=alias):
                    tags = self.fusion.fuse(self.rules.extract(f"{alias}本体故障。", "e"), [])
                    self.assertIn(("AUX_TRANSFORMER", alias), {(tag.code, tag.span) for tag in tags})
                    text = f"{alias}附近的照明支路跳闸。"
                    location = self.rules.extract(text, "e")
                    self.assertTrue({"AUX_TRANSFORMER", "TRANSFORMER"}.isdisjoint(tag.code for tag in location))
            tags = self.rules.extract("高压厂用变压器异常，另一台变压器油温高。", "e")
            device_spans = [(tag.code, tag.span) for tag in tags if tag.category == "device_type"]
            self.assertCountEqual(device_spans, [("AUX_TRANSFORMER", "高压厂用变压器"), ("TRANSFORMER", "变压器")])

    def test_approved_boiler_components_survive_fusion_without_tfidf(self):
        with patch.dict(DEVICE_TYPE_DICT, dict(rule_synonyms())):
            cases = (
                ("Bb炉左侧墙长伸缩式吹灰器SL02无法操作。", "吹灰器"),
                ("A侧再热器出口联箱漏汽。", "再热器"),
            )
            for text, evidence in cases:
                with self.subTest(text=text):
                    tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
                    device = next((t for t in tags if t.code == "BOILER"), None)
                    self.assertIsNotNone(device)
                    self.assertEqual(device.span, evidence)
                    self.assertAlmostEqual(device.confidence, 0.38)

    def test_boiler_component_used_as_location_does_not_get_device_tag(self):
        text = "再热器附近照明支路跳闸，照明无电。"
        tfidf = TFIDFExtractor()
        with patch.dict(DEVICE_TYPE_DICT, dict(rule_synonyms())):
            tags = self.rules.extract(text, "e")
            self.assertNotIn("BOILER", {t.code for t in tags})
            result = self.fusion.fuse(tags, [], tfidf_tags=tfidf.extract(text, "e"))
            self.assertNotIn("BOILER", {t.code for t in result})

    def test_instrument_category_has_explicit_abnormal_signal_evidence(self):
        cases = (
            ("Bb机组脱硫二级吸收塔石膏PH值不准。", "PH值不准"),
            ("Cc一级吸收塔石膏浆液pH计不准。", "pH计不准"),
            ("Bb炉高温过热器B侧二级减温水调门反馈跳变", "调门反馈跳变"),
            ("干除渣液压关断门3A1开到位限位器故障。", "开到位限位器故障"),
        )
        with patch.dict(DEVICE_TYPE_DICT, dict(rule_synonyms())):
            for text, evidence in cases:
                with self.subTest(text=text):
                    tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
                    self.assertIn(("INSTRUMENT", evidence), {(t.code, t.span) for t in tags})

    def test_stable_process_ph_and_normal_valve_feedback_are_not_instrument_faults(self):
        for text in ("实测吸收塔石膏pH值偏低，加药量调整后趋稳。",
                     "减温水调门反馈正常，高温过热器管道漏水。",
                     "复测未发现减温水调门反馈跳变。"):
            with self.subTest(text=text):
                tags = self.fusion.fuse(self.rules.extract(text, "e"), [])
                self.assertNotIn("INSTRUMENT", {t.code for t in tags})

    def test_generic_control_valve_is_not_an_alias_for_the_turbine(self):
        with patch.dict(DEVICE_TYPE_DICT, dict(rule_synonyms())):
            tags = self.rules.extract("高温过热器减温水调门反馈跳变。", "e")
            self.assertNotIn("TURBINE", {t.code for t in tags})
            turbine_tags = self.rules.extract("汽轮机中调门行程短。", "e")
            self.assertIn("TURBINE", {t.code for t in turbine_tags})
