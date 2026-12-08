# -*- coding: utf-8 -*-
"""诊断：打印服务端返回的原始 point_list，看看到底几个点、每个点的原始字段。"""
import json
import sys

sys.path.insert(0, r"D:\YZX\校园跑\程序")
sys.path.insert(0, r"D:\YZX\校园跑\程序\webapp")

from lplib import Session  # noqa: E402

SESSION = r"D:\YZX\校园跑\程序\_private\webapp_session.json"

d = json.load(open(SESSION, encoding="utf-8"))
s = Session(host=d["host"], school_id=d["school_id"], uid=d["uid"],
            token=d["token"], student_num=d.get("student_num"))
s.get_terms()
br = s.before_run()

rule = br.get("run_line_info") or {}
plist = rule.get("point_list") or []

print("=" * 60)
print("学校:", br.get("school_name"), "| school_id:", br.get("school_id"))
print("跑区:", br.get("run_zone_name"), "| run_zone_id:", br.get("run_zone_id"))
print("本次需要打卡数 total_log_num:", br.get("total_log_num"))
print("point_list 原始条数:", len(plist))
print("=" * 60)

ok = 0
for i, p in enumerate(plist):
    jw = p.get("jingwei")
    usable = False
    if jw and "," in str(jw):
        try:
            float(str(jw).split(",")[0]); float(str(jw).split(",")[1])
            usable = True
        except ValueError:
            pass
    if usable:
        ok += 1
    print(f"\n[{i}] id={p.get('id')!r}")
    for k, v in p.items():
        sv = str(v)
        print(f"     {k:16s} = {sv[:70]}")
    print(f"     → 可生成轨迹: {'是' if usable else '否（jingwei 缺失或格式不对）'}")

print()
print("=" * 60)
print(f"总计 {len(plist)} 个点，其中 {ok} 个可用于生成轨迹")
if len(plist) != ok:
    print("注意：有 %d 个点因为 jingwei 字段问题被跳过" % (len(plist) - ok))
print("=" * 60)
