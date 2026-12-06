---
title: SentinelAI
emoji: 🛡️
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: true
short_description: AI fraud detection for UPI, IMPS, NEFT and RTGS payments
---

# SentinelAI: live demo

Multi-layer AI fraud detection for Indian banking payments, by
[Purna Chandra Rao Parchuri](https://github.com/PURNACHANDRARAOPARCHURI).
Source code and documentation: https://github.com/PURNACHANDRARAOPARCHURI/SentinelAI

**Demo logins** (password `Sentinel@123`):

| Role | E-mail | What to try |
|---|---|---|
| Customer | `customer@sentinel.demo` | Send Rs.850 to `MR0000000001` (approved), Rs.2,500 to the mule account `MU0000000000` (flagged), or a UPI payment above Rs.1,00,000 (OTP step-up) |
| Analyst | `analyst@sentinel.demo` | Review queue, case details, fraud-ring graph |
| Admin | `admin@sentinel.demo` | Monitoring, rules, audit log |

One-time passwords are not sent by SMS or e-mail in this demo. They appear at **`/demo-inbox`**.

All data is synthetic and is reset whenever the Space restarts. Explanations are templated here: the
local LLM does not fit the free CPU tier. Never enter real personal or banking details.
