#!/usr/bin/env python3
# 查 WorkBuddy 账号积分余额/到期/近7天消耗（panel 本机接口，api_key 为空时免鉴权）
import json, urllib.request
def get(p):
    with urllib.request.urlopen("http://127.0.0.1:7863" + p, timeout=30) as r:
        return json.load(r)
ov = get("/panel/api/overview")
total = 0
for a in ov.get("accounts", []):
    total += a.get("credits", 0)
    print(a.get("nickname"), a.get("realm"), "credits", a.get("credits"), "/", a.get("credits_total"),
          "earliest_expiry", a.get("credits_earliest_expiry"), "remaining", a.get("credits_earliest_remaining"))
print("total credits:", total)
try:
    u = get("/panel/api/usage?hours=168")
    print("usage 7d:", json.dumps(u, ensure_ascii=False)[:500])
except Exception as e:
    print("usage fetch failed:", e)
