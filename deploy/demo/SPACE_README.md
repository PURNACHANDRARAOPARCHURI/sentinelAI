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
| Customer | `customer@sentinel.demo` | From account `SB0000000000`: send Rs.850 by UPI to the merchant `MR0000000001` (approved in milliseconds), then Rs.2,500 to the mule account `MU0000000000` (flagged for review, with the network-graph reason). Larger or unusual payments get an OTP step-up or go to review, depending on the risk score. |
| Analyst | `analyst@sentinel.demo` | Review queue, case details, fraud-ring graph |
| Admin | `admin@sentinel.demo` | Monitoring, rules, audit log |

One-time passwords are not sent by SMS or e-mail in this demo. They appear at **`/demo-inbox`**.

All data is synthetic and is reset whenever the Space restarts. Explanations are templated here: the
local LLM does not fit the free CPU tier. Never enter real personal or banking details.
