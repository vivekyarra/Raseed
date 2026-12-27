# How Raseed works

```
TMS feed ──poll / webhook──▶ case ──▶ conversation ──▶ decision ──▶ outbox ──▶ TMS
                                        ▲      │                       │         │
                              chat / voice     └── console, takeover   └◀─ read-back ─┘
                                                                          │
                                                                       receipt
```

One FastAPI app, one Postgres database (SQLite locally). No queue and no worker.

| File | Job |
|---|---|
| `app/nlu.py`, `app/address.py` | Read a message with rules |
| `app/llm.py` | Ask Gemini when the rules don't know most of the words. Masked text only |
| `app/conversation.py` | Decide the next step |
| `app/replies.py` | The only words a customer can ever see from the agent |
| `app/outbox.py` | Save, send, verify and recover every write |
| `app/tms.py` | Rate limit, retries, one send per write |
| `app/reminders.py` | Poll, webhook, one reminder, hand-off |
| `app/receipt.py`, `app/auditor.py`, `app/metrics.py` | Proof, drift checks, numbers |
| `app/fake_tms.py` | A TMS that fails on purpose, for tests |

## One turn
1. **STOP** is checked first, by code.
2. Rules read the message. If they know fewer than 70% of the words, Gemini gives a second reading.
3. Code picks the next step and replies from a fixed template.
4. We read the change back once. Only an explicit yes goes further, and only rules can recognise a yes. The model cannot.

## One write
```
yes ─▶ save decision + yes in one commit ─▶ send with its own key ─▶ read the shipment
                                               │ no reply / 5xx           │ matches ─▶ verified ─▶ "Booked"
                                               ▼                          │ differs ─▶ unknown
                                            unknown ─▶ read the shipment first ─▶ retry with the SAME key
```
After 10 attempts a person is asked to look. The customer hears "booked" only after `verified`.

## What we learned about the TMS, and what it forced
| We tested | Result | So we |
|---|---|---|
| Same key, different date | 200 with the **old** booking, nothing written | Give every decision its own key |
| Same key, different shipment | 200 with the **other** shipment's booking | Put the shipment in the key, and never trust a 200 |
| Book A, change to B, back to A | A key made from the content replays A and leaves B booked | Number the decisions instead |
| Address or prepaid update | Status stays `NDR` | Go on to ask for a slot |
| Re-attempt after a return | Accepted | Block it ourselves |
| Any write after opt-out | 409, but the NDR stays open in the feed | Check opt-out before every message |
| `valid: true` for a pincode | Only means six digits | Check `serviceable` |
| 36 writes in a row | No lost replies | Built a fake TMS that loses them |

## Choices and what they cost
| Choice | Why | Cost |
|---|---|---|
| Rules first, model second | Fast, free, testable, and private by default | New slang needs the model or a new phrase |
| Fixed replies, no generated text | The agent cannot invent a discount or a link | Less chatty |
| Finish the write inside the customer's request | No worker on free hosting | A reply can take seconds if the TMS is slow |
| Postgres advisory lock per conversation | Two "yes" messages at once make one booking, across servers | One extra connection per turn |
| Wait for the rate limit instead of failing | A slow booking beats a lost one | Up to a minute under heavy load |
| Opt-out covers the phone number, but only the shipment in sandbox and grader chats | All sandbox test parcels share one phone number; one STOP would silence every test | Differs from production, on purpose |

## Known limits
- The scheduled job runs on GitHub Actions, which can be late. Reminders may be too. Bookings are not affected.
- The sandbox never reports a delivery, so "delivered" is shown as not measurable.
- Channels are a web chat and a browser call. Twilio phone calls are coded but untested on a real number.
- The voice page depends on the browser's speech support; Chrome works best.
