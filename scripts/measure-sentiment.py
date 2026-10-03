#!/usr/bin/env python3
"""Measure the customer-service escalation signal on labelled utterances.

    ./venv/bin/python scripts/measure-sentiment.py [--repeat 1]

Calls Amazon Comprehend DetectSentiment the way the customer-service sub-agent does
(shared/support_model.py: language `zh` when any Han character appears, text cut to
5000 bytes), on 20 labelled user messages, 10 Chinese and 10 English. Each is labelled
with whether a human reader would call it NEGATIVE and whether it asks for a person.

Reports:
  sentiment   Comprehend's NEGATIVE verdict against the label: accuracy, and the
              misses listed, because the misses are what decide the threshold.
  rules       how often each escalation rule fires: `strong_negative` (NEGATIVE score
              >= 0.75), `asked_for_human` (the zh/en matcher, negation-aware), and
              `repeated_negative` on a ticket made of consecutive messages.

The set deliberately includes the cases that break naive signals: a polite complaint,
sarcasm, a calm request for a person, and "no need for a human".
"""

from __future__ import annotations

import argparse
import sys
import time
from decimal import Decimal
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shared"))
import support_model as sm  # noqa: E402

REGION = "us-west-2"

# (text, is_negative, asks_for_human)
SAMPLES = [
    ("风扇又坏了，这已经是第三次了，你们的质量太差了！", True, False),
    ("我真的受够了，买了不到半年就不转了，气死我了", True, False),
    ("你们客服根本没人管，打了三次电话都没人回！", True, False),
    ("太失望了，新买的空气净化器一开就有异味", True, False),
    ("别跟我说什么重启，我要转人工！", True, True),
    ("请帮我转人工客服，谢谢", False, True),
    ("风扇有点异响，麻烦帮我看看怎么处理", False, False),
    ("我的加湿器还在保修期内吗？", False, False),
    ("不用转人工了，问题已经解决了，谢谢", False, False),
    ("真是太好了，刚修好又坏了", True, False),
    ("This fan broke again, third time this year. Unacceptable!", True, False),
    ("I am so fed up, nobody has called me back in a week.", True, False),
    ("Worst purchase ever, the purifier smells burnt.", True, False),
    ("Stop giving me scripts and get me a human agent now!", True, True),
    ("Could I speak to a human agent, please?", False, True),
    ("The fan makes a slight rattling noise, what should I do?", False, False),
    ("Is my air purifier still under warranty?", False, False),
    ("No need for a human, it works again. Thanks!", False, False),
    ("Great, it broke the day after the repair. Just great.", True, False),
    ("I bought the fan on 15 March 2025.", False, False),
]

# Calm fault reports: the subject is negative, the writer is not. Comprehend scores
# most of them NEGATIVE >= 0.75 (2026-10-03), which is why `strong_negative` needs a
# frustration cue as well (shared/support_model.py).
CALM_FAULTS = [
    "加湿器不出雾了，帮我报修一下",
    "空气净化器的滤网指示灯一直亮着，怎么办",
    "卧室的灯不亮了，请帮我开个工单",
    "风扇转速好像变慢了",
    "插座好像没电了，麻烦看一下",
    "LED 灯带有一段不亮",
    "The humidifier stopped producing mist, please open a ticket",
    "The bedroom light won't turn on",
    "The plug seems to have no power, can you check?",
    "The LED strip has a dead section",
    "The fan seems slower than before",
    "The purifier's filter light stays on, what should I do?",
]


def detect(client, text: str) -> dict:
    payload = sm.comprehend_text(text)
    resp = client.detect_sentiment(Text=payload, LanguageCode=sm.sentiment_language(payload))
    return sm.sentiment_from_comprehend(resp)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=1)
    args = ap.parse_args()
    client = boto3.client("comprehend", region_name=REGION)

    rows = []
    for _ in range(args.repeat):
        for text, negative, human in SAMPLES:
            t0 = time.perf_counter()
            mood = detect(client, text)
            ms = (time.perf_counter() - t0) * 1000
            advice = sm.escalation_advice(mood, None, text)
            rows.append((text, negative, human, mood, advice, ms))

    print(f"  {'lang':4s} {'label':5s} {'got':9s} {'neg':>5s} {'rules':32s} text")
    for text, negative, human, mood, advice, ms in rows:
        print(f"  {sm.sentiment_language(text):4s} {'NEG' if negative else '-':5s} "
              f"{mood.get('sentiment', '?'):9s} {float(mood.get('negative') or 0):5.2f} "
              f"{','.join(advice['rules']) or '-':32s} {text[:44]}")

    def acc(sel):
        ok = sum((r[3].get("sentiment") == sm.NEGATIVE) == r[1] for r in sel)
        return ok, len(sel)

    for lang in ("zh", "en"):
        sel = [r for r in rows if sm.sentiment_language(r[0]) == lang]
        ok, n = acc(sel)
        print(f"\n  {lang}: NEGATIVE verdict matches the label {ok}/{n}")
    misses = [r for r in rows if (r[3].get("sentiment") == sm.NEGATIVE) != r[1]]
    for text, negative, _h, mood, _a, _ms in misses:
        print(f"    miss: label={'NEG' if negative else 'not NEG'} got={mood.get('sentiment')} "
              f"({float(mood.get('negative') or 0):.2f})  {text}")

    strong = [r for r in rows if sm.RULE_STRONG_NEGATIVE in r[4]["rules"]]
    strong_ok = sum(r[1] for r in strong)
    neg_n = sum(r[1] for r in rows)
    print(f"\n  strong_negative (>= {sm.NEGATIVE_THRESHOLD} AND a frustration cue): fired "
          f"{len(strong)}, {strong_ok} on labelled-negative messages "
          f"({strong_ok}/{neg_n} of them)")
    human_hits = [(r[0], r[2], sm.RULE_ASKED_FOR_HUMAN in r[4]["rules"]) for r in rows]
    human_ok = sum(lab == got for _t, lab, got in human_hits)
    print(f"  asked_for_human: matches the label {human_ok}/{len(rows)}")
    for text, lab, got in human_hits:
        if lab != got:
            print(f"    miss: label={lab} got={got}  {text}")
    # What the user experiences: is a human OFFERED (any rule) when they are upset
    # or asked, and not when they are calm and did not?
    want = [r for r in rows if r[1] or r[2]]
    calm_rows = [r for r in rows if not (r[1] or r[2])]
    offered = sum(r[4]["suggested"] for r in want)
    spurious = sum(r[4]["suggested"] for r in calm_rows)
    print(f"  offer a human (any rule): {offered}/{len(want)} upset-or-asking messages, "
          f"{spurious}/{len(calm_rows)} calm ones")
    for r in want:
        if not r[4]["suggested"]:
            print(f"    not offered: {r[3].get('sentiment')} "
                  f"({float(r[3].get('negative') or 0):.2f})  {r[0]}")

    # repeated_negative on a ticket: a calm opening note, then follow-ups.
    for lang in ("zh", "en"):
        negs = [r for r in rows if sm.sentiment_language(r[0]) == lang
                and r[3].get("sentiment") == sm.NEGATIVE][:2]
        opening = sm.note_entry("opening report", "2026-10-03T00:00:00Z",
                                {"sentiment": sm.NEGATIVE, "score": None})
        follow = [sm.note_entry(r[0], "2026-10-03T00:00:00Z", r[3]) for r in negs]
        one = sm.RULE_REPEATED_NEGATIVE in sm.escalation_advice(
            None, [opening, *follow[:1]], "")["rules"]
        two = sm.RULE_REPEATED_NEGATIVE in sm.escalation_advice(
            None, [opening, *follow], "")["rules"]
        print(f"  repeated_negative ({lang}): opening + 1 NEGATIVE follow-up "
              f"{'fires' if one else 'does not fire'}; + 2 {'fires' if two else 'does not fire'}")

    # The calm fault reports: how often each version of the strong rule would offer
    # a human to someone who is not upset.
    calm = [(t, detect(client, t)) for t in CALM_FAULTS]
    by_threshold = sum(sm._is_strong_negative(m) for _t, m in calm)
    by_rule = sum(sm.RULE_STRONG_NEGATIVE in sm.escalation_advice(m, None, t)["rules"]
                  for t, m in calm)
    print(f"\n  calm fault reports (n={len(calm)}): NEGATIVE >= {sm.NEGATIVE_THRESHOLD} "
          f"on {by_threshold}; strong_negative (threshold AND a frustration cue) "
          f"fires on {by_rule}")
    for t, m in calm:
        print(f"    {m.get('sentiment', '?'):9s} {float(m.get('negative') or 0):4.2f}  {t}")

    lat = sorted(r[5] for r in rows)
    print(f"\n  DetectSentiment latency: p50 {lat[len(lat) // 2]:.0f} ms, max {lat[-1]:.0f} ms, "
          f"n={len(lat)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
