# How Raseed works

```
Parcel fails ─▶ chat ─▶ understand ─▶ read back ─▶ customer says yes ─▶ save ─▶ send ─▶ check ─▶ receipt
   (TMS)                 rules, then                                   (our DB)   (TMS)
                         Gemini
```

One Python app (FastAPI), one Postgres database. No queue and no background worker.

## Where things are
| File | Job |
|---|---|
| `app/conversation.py` | Decides the next step. **Start here** |
| `app/nlu.py`, `app/address.py` | Read a message with rules |
| `app/llm.py` | Ask Gemini when the rules are not sure |
| `app/replies.py` | Every sentence the agent can say |
| `app/outbox.py` | Save, send, check and finish each change |
| `app/tms.py` | Talk to the TMS: speed limit, retries |
| `app/reminders.py` | New parcels, one reminder, scheduled job |
| `app/receipt.py`, `app/auditor.py`, `app/metrics.py` | Receipt, daily check, numbers |
| `app/routes_*.py` | Web pages and endpoints |
| `app/fake_tms.py` | A TMS that fails on purpose, for tests |

## One message
1. If it says STOP, we stop. Code checks this first.
2. Rules read it. If they know fewer than 70% of the words, Gemini reads it too.
3. Code chooses the next step and a fixed sentence.
4. We read the change back. Only a clear yes goes further.

**Gemini can suggest. It cannot say yes, change the TMS, or write to the customer.** It never sees an address message. Names, phones and pincodes are hidden.

## One change
1. Save the change and the yes together, before we send anything.
2. Send it once, with its own key.
3. Read the parcel. If it matches, say "booked".
4. No answer? Read the parcel first. If the change is not there, send again **with the same key**.

After 10 tries, a person gets it.

## What we learned from the TMS
| We tested | It does | So we |
|---|---|---|
| Same key, new date | Returns the old booking as a success | Use a new key for each decision |
| Same key, other parcel | Returns the other parcel's booking | Put the parcel in the key, and always check |
| Book A, then B, then A | A key made from the content leaves B booked | Number the decisions |
| Change address or payment | Does not book a delivery | Ask for a day next |
| Book after a return | Accepts it | Refuse it ourselves |
| STOP | Blocks changes, but still lists the parcel | Check for STOP before every message |

## Choices
| Choice | Why | Cost |
|---|---|---|
| Rules first, then AI | Fast, private, easy to test | New slang needs Gemini or a new rule |
| Fixed sentences | Cannot promise money | Less chatty |
| Finish inside the customer's request | No worker to pay for | A slow TMS makes a slow reply |
| One lock per chat, in Postgres | Two yeses at once make one booking | One more connection |
| Wait at the TMS speed limit | A late booking is better than a lost one | Up to a minute when busy |

## Limits
- The scheduled job runs on GitHub, which can be late. Reminders can be late too. Bookings are not affected.
- The sandbox does not report deliveries, so we count bookings, not deliveries.
- STOP covers a phone number. In sandbox and grader chats it covers one parcel, because all test parcels share one phone.
- Channels are a web chat and a browser call. Real WhatsApp is next.
