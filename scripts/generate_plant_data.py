"""Generate the larger synthetic plant: staff roster, historical case library and a large order set.

Everything is fictional and reproducible (fixed seed). Outputs under data/synthetic/:
  roster.json        4 units; engineers of four specialties (push recipients), maintenance staff of
                     three disciplines with skills / level / shift / current load (dispatch), and duty
                     staff in four shift teams
  case_library.json  handled historical defects: phenomenon text, cause code (consult_taxonomy.json),
                     handling, work types, outcome, who handled it — used by the consultation's case
                     retriever; never contains the consultation test cases
  orders_large.json  2,000 orders in the format of POST /predict, for scale tests

Usage:
  python scripts/generate_plant_data.py [--cases 400] [--orders 2000] [--seed 20261112]
"""
import argparse
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNITS = ["#1", "#2", "#3", "#4"]
SURNAMES = "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜"

# (discipline, device code, device phrase, component, phenomenon templates, cause, handling, work types, skill)
# {u} unit, {a}/{b} numbers. Illustrative scenarios only, not maintenance guidance.
TEMPLATES = [
    ("机务", "FWP", "给水泵", "驱动端轴承", ["{u}机{s}给水泵驱动端振动升至 {a}mm/s，轴承温度同步升到 {b}℃"], "M_BEARING",
     "停泵检查更换驱动端轴承，复测振动正常", ["WT_ROTATING"], "泵类"),
    ("机务", "FWP", "给水泵", "联轴器", ["{u}机{s}给水泵振动以 2 倍转频为主，联轴器处温度偏高"], "M_MISALIGN",
     "停泵复查对中，调整后振动恢复", ["WT_ROTATING"], "泵类"),
    ("机务", "BOILER", "引风机", "叶轮", ["{u}炉{s}引风机振动缓慢升至 {a}mm/s，频谱以 1 倍转频为主"], "M_UNBALANCE",
     "停运后进入风道清理叶轮积灰，做动平衡", ["WT_ROTATING", "WT_CONFINED"], "风机"),
    ("机务", "BOILER", "一次风机", "轴承箱", ["{u}炉{s}一次风机轴承温度升至 {b}℃，油位计显示油位偏低"], "M_LUBE",
     "补油并更换润滑油，温度回落", ["WT_INSPECT"], "风机"),
    ("机务", "CWP", "循环水泵", "填料", ["{u}机{s}循环水泵填料处漏水增大，泵坑积水"], "M_SEAL",
     "停泵更换填料", ["WT_ROTATING"], "泵类"),
    ("机务", "BOILER", "磨煤机", "地脚螺栓", ["{u}炉{s}磨煤机振动增大，就地发现地脚螺栓松动"], "M_LOOSE",
     "紧固地脚螺栓并复测", ["WT_ROTATING"], "磨煤机"),
    ("机务", "TURBINE", "抽汽逆止门", "阀杆", ["{u}机{s}段抽汽逆止门开关不到位，阀杆有卡涩痕迹"], "M_VALVE",
     "停机检修时解体处理阀杆", ["WT_PRESSURE"], "阀门"),
    ("机务", "CONDENSER", "凝汽器", "冷却管", ["{u}机凝汽器端差增大到 {a}℃，循环水进出口温升正常"], "M_BLOCK",
     "胶球清洗并半侧隔离清洗冷却管", ["WT_PRESSURE", "WT_CONFINED"], "换热器"),
    ("机务", "GENERATOR", "氢冷器", "冷却水侧", ["{u}发电机冷氢温度升至 {b}℃，氢冷器冷却水流量下降"], "M_COOLING",
     "清洗冷却水滤网，恢复流量", ["WT_PRESSURE"], "换热器"),
    ("机务", "CONDENSER", "凝结水泵", "入口", ["{u}机{s}凝结水泵出口压力下降，泵体有噼啪声，热井水位低"], "M_CAVITATION",
     "调整热井水位，检查入口滤网", ["WT_INSPECT"], "泵类"),
    ("机务", "BOILER", "水冷壁", "管壁", ["{u}炉 {a}m 层水冷壁附近有泄漏声，补水量增加"], "M_PIPE",
     "停炉后进入炉膛割管更换", ["WT_PRESSURE", "WT_HOT", "WT_CONFINED", "WT_HEIGHT"], "锅炉受热面"),
    ("电气", "CWP", "循环水泵电机", "绕组", ["{u}机{s}循环水泵电机合闸后速断保护动作跳闸"], "E_MOTOR_WINDING",
     "测量绝缘发现绕组接地，返厂修理", ["WT_ELECTRIC"], "电机"),
    ("电气", "BOILER", "给煤机", "控制电源", ["{u}炉{s}给煤机突然停运，就地控制回路保险熔断"], "E_POWER",
     "更换保险并查明回路短路点", ["WT_ELECTRIC"], "低压回路"),
    ("电气", "TRANSFORMER", "主变冷却器", "接触器", ["{u}主变冷却器{s}段电源接触器频繁吸合释放"], "E_BREAKER",
     "更换接触器", ["WT_ELECTRIC"], "开关柜"),
    ("电气", "FWP", "前置泵电机", "保护定值", ["{u}机{s}前置泵启动时过流保护误动，电机本体检查无异常"], "E_PROTECTION",
     "核对并修正启动时间定值", ["WT_INSPECT"], "继电保护"),
    ("电气", "AUX_TRANSFORMER", "6kV 开关柜", "触头", ["红外测温 {u}机6kV {s}段开关柜触头 {b}℃，其他相正常"], "E_CABLE",
     "停电处理触头接触面", ["WT_ELECTRIC"], "开关柜"),
    ("电气", "BOILER", "送风机电机", "电源", ["{u}炉{s}送风机电机三相电流不平衡约 {a}%"], "E_PHASE",
     "检查电缆头与开关，处理一相接触不良", ["WT_ELECTRIC"], "电机"),
    ("电气", "GENERATOR", "发电机", "定子绝缘", ["{u}发电机定子绝缘监测值下降，零序电压升高"], "E_INSULATION",
     "停机检查定子绕组端部，干燥处理", ["WT_ELECTRIC"], "发电机"),
    ("电气", "EXCITER", "励磁调节器", "通道", ["{u}机励磁调节器{s}通道报故障并切换"], "E_EXCITER",
     "更换故障通道板件", ["WT_ELECTRIC"], "励磁"),
    ("电气", "BOILER", "给煤机变频器", "散热", ["{u}炉{s}给煤机变频器过热跳闸，柜内风扇停转"], "E_DRIVE",
     "更换散热风扇，清理滤网", ["WT_ELECTRIC"], "变频器"),
    ("热控", "INSTRUMENT", "振动测点", "探头", ["{u}机{s}瓦 X 向振动突然显示 {c}μm，Y 向与就地测振正常"], "I_SENSOR",
     "更换探头与前置器，强制保护信号后处理", ["WT_INSTRUMENT_ONLINE"], "TSI"),
    ("热控", "INSTRUMENT", "温度测点", "接线", ["{u}机{s}轴承温度一个测点来回跳变，另一测点稳定"], "I_SIGNAL",
     "紧固接线端子，处理屏蔽", ["WT_INSTRUMENT_ONLINE"], "测点"),
    ("热控", "DCS", "DCS 控制器", "卡件", ["{u}机 DCS 第 {d} 对控制器一侧报故障并切换"], "I_CARD",
     "更换故障卡件，确认冗余切换正常", ["WT_INSTRUMENT_ONLINE"], "DCS"),
    ("热控", "DCS", "控制逻辑", "定值", ["{u}机{s}联锁逻辑动作时序与设计不符，造成设备误启"], "I_LOGIC",
     "核对并修改逻辑，经审批后下装", ["WT_INSTRUMENT_ONLINE"], "DCS"),
    ("热控", "INSTRUMENT", "调门执行机构", "定位器", ["{u}机{s}调门指令与反馈偏差大，定位器报警"], "I_ACTUATOR",
     "更换定位器并重新标定行程", ["WT_INSTRUMENT_ONLINE"], "执行机构"),
    ("热控", "DCS", "热控电源柜", "电源模块", ["{u}机热控电源柜{s}路电源模块故障，冗余电源带载"], "I_POWER",
     "更换电源模块", ["WT_INSTRUMENT_ONLINE"], "DCS"),
    ("热控", "DCS", "DCS 网络", "交换机", ["{u}机 DCS {s}网交换机故障，另一网正常"], "I_COMM",
     "更换交换机并检查网络负荷", ["WT_INSTRUMENT_ONLINE"], "DCS"),
]
SIDES = ["A", "B", "C", "1号", "2号", "3号"]
SKILLS = {"机务": ["泵类", "风机", "磨煤机", "阀门", "换热器", "锅炉受热面", "汽机本体", "焊接"],
          "电气": ["电机", "开关柜", "低压回路", "继电保护", "发电机", "励磁", "变频器", "变压器"],
          "热控": ["DCS", "TSI", "测点", "执行机构", "DEH", "变送器"]}
ROLE_CODES = {"汽轮机专工": "turb", "电气专工": "elec", "锅炉专工": "boil", "热控专工": "inst"}
ROLE_DEVICES = {"汽轮机专工": {"TURBINE": 1.0, "FWP": 0.7}, "电气专工": {"TRANSFORMER": 1.0, "GENERATOR": 0.8, "EXCITER": 0.9},
                "锅炉专工": {"BOILER": 1.0, "FWP": 0.8}, "热控专工": {"INSTRUMENT": 1.0, "DCS": 1.0}}


def name(rng, used):
    while True:
        n = rng.choice(SURNAMES) + rng.choice("明华强伟军磊洋勇杰涛斌超鹏辉刚平")
        if n not in used:
            used.add(n)
            return "虚构-" + n


def roster(rng):
    used, people = set(), []
    for unit in UNITS:
        for role, devices in ROLE_DEVICES.items():
            people.append({"user_id": f"eng-{ROLE_CODES[role]}-{unit[1]}", "name": name(rng, used), "kind": "engineer", "role": role,
                           "responsible_units": [unit], "device_interests": devices})
    for disc, skills in SKILLS.items():
        for i in range(8):
            people.append({"user_id": f"mnt-{ {'机务': 'm', '电气': 'e', '热控': 'i'}[disc]}-{i + 1:02d}",
                           "name": name(rng, used), "kind": "maintenance", "discipline": disc,
                           "skills": sorted(rng.sample(skills, 3)), "level": rng.choice(["高级工", "中级工", "中级工", "初级工"]),
                           "shift": rng.choice(["白班", "白班", "A值", "B值"]), "open_tasks": rng.randint(0, 5)})
    for team in "ABCD":
        people.append({"user_id": f"duty-{team}-chief", "name": name(rng, used), "kind": "duty", "role": "值长", "team": team})
        for j in (1, 2):
            people.append({"user_id": f"duty-{team}-{j}", "name": name(rng, used), "kind": "duty", "role": "值班员", "team": team})
    # 排班：本周每天的当班值别（四值三倒的简化）
    start = datetime(2026, 11, 9)
    schedule = [{"date": (start + timedelta(days=d)).strftime("%Y-%m-%d"),
                 "day": "ABCD"[d % 4], "night": "ABCD"[(d + 2) % 4]} for d in range(14)]
    return {"metadata": {"synthetic": True, "description": "虚构电厂人员名单：姓名均为虚构（带“虚构-”前缀），技能、负荷、排班随机生成，仅用于演示和测试。"},
            "units": UNITS, "people": people, "schedule": schedule}


def fill(rng, text, unit):
    return text.format(u=unit, s=rng.choice(SIDES), a=rng.randint(4, 12), b=rng.randint(70, 98),
                       c=rng.randint(120, 250), d=rng.randint(2, 20))


def case_library(rng, n, maint):
    start = datetime(2025, 1, 5, 9, tzinfo=timezone(timedelta(hours=8)))
    cases = []
    for i in range(n):
        disc, dev, device, comp, texts, cause, handling, wts, skill = TEMPLATES[i % len(TEMPLATES)]
        unit = rng.choice(UNITS)
        who = rng.choice([m for m in maint if m["discipline"] == disc])
        transferred = rng.random() < 0.12
        cases.append({"case_id": f"HIST-{i + 1:04d}", "unit_no": unit, "discipline": disc, "device_code": dev,
                      "device": device, "component": comp, "phenomenon": "【模拟】" + fill(rng, rng.choice(texts), unit),
                      "cause": cause, "handling": handling, "work_types": wts, "skill": skill,
                      "outcome": rng.choice(["已消缺", "已消缺", "已消缺", "已消缺，一周后复发"]),
                      "handled_by": who["user_id"], "transferred": transferred,
                      "hours_to_fix": round(rng.uniform(1.5, 30), 1),
                      "closed_at": (start + timedelta(hours=37 * i)).isoformat()})
    return {"metadata": {"synthetic": True, "description": "虚构的历史缺陷处理记录（按模板生成），供会诊的历史案例检索员使用；与会诊测试题不重复。"},
            "cases": cases}


def orders_large(rng, n):
    levels = ["一般"] * 8 + ["重要"] * 4 + ["紧急"] + ["建议"] * 2
    start = datetime(2026, 9, 1, 8, tzinfo=timezone(timedelta(hours=8)))
    out = []
    for i in range(n):
        disc, dev, device, comp, texts, cause, handling, wts, skill = rng.choice(TEMPLATES)
        unit = rng.choice(UNITS)
        body = fill(rng, rng.choice(texts), unit)
        out.append({"event_id": f"BIG-{i + 1:05d}", "title": f"【模拟】{body[:18]}", "content": f"本条为虚构演示工单。{body}。",
                    "level": rng.choice(levels), "unit_no": unit, "occurred_at": (start + timedelta(minutes=31 * i)).isoformat(),
                    "label": {"discipline": disc, "device_code": dev, "cause": cause}})
    return {"metadata": {"synthetic": True, "description": "按模板生成的大批量虚构工单，用于规模测试；label 是模板自带的标签，不是人工标注。"},
            "orders": out}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", type=int, default=400)
    ap.add_argument("--orders", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=20261112)
    a = ap.parse_args()
    rng = random.Random(a.seed)
    r = roster(rng)
    maint = [p for p in r["people"] if p["kind"] == "maintenance"]
    out = ROOT / "data/synthetic"
    for fname, value in [("roster.json", r), ("case_library.json", case_library(rng, a.cases, maint)),
                         ("orders_large.json", orders_large(rng, a.orders))]:
        (out / fname).write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    kinds = {}
    for p in r["people"]:
        kinds[p["kind"]] = kinds.get(p["kind"], 0) + 1
    print(f"people {len(r['people'])} {kinds}; cases {a.cases}; orders {a.orders}")


if __name__ == "__main__":
    main()
