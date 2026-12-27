# Raseed · रसीद

**A rescue desk for failed deliveries that can prove every change it made.**

Last quarter a vendor retried a reschedule on Dellivery's TMS, and the courier got the same parcel twice. So Raseed is built around a receipt (*raseed* in Hindi). For every parcel it shows five things:

1. What the customer wrote
2. What we understood
3. What we read back, and their yes
4. The one write we sent to the TMS
5. What the TMS says now, read back separately

If a booking is wrong, the receipt shows which step broke, and one button corrects it.

**Live:** https://raseed-pi.vercel.app · **Desk:** https://raseed-pi.vercel.app/login → *Enter as a judge* (no password)

*Built for India AI Open, Round 2 (FDE). Dellivery is the brief's fictional client.*

## Try it in two minutes
1. Open **/play**, pick a reason and language, and chat as the customer. Try `kal shaam ko aa jao`, then `haan`.
2. Open the desk, find your parcel and read its receipt.
3. Go to **Break switch**, arm *Drop the reply*, and book again. The TMS books it, we never hear back, and there is still exactly **one** booking.
4. Take over a chat and reply as a human. The agent stays silent until you hand it back.

## What it does
- **Talks** in English, Hinglish, Hindi and Tamil, and replies in the language the customer uses.
- **Fixes** the slot, the address (with a pincode check), or the payment mode, or confirms a return. One read-back, one yes.
- **Handles real people:** changes of mind, "not evening, come morning", "after 5", a 5-digit pincode, "don't send it back".
- **Writes once.** Every decision has its own key and is saved before it is sent. A lost reply is checked, never blindly repeated.
- **Stays safe.** Customer messages are fixed templates, so it cannot promise a refund. STOP is permanent. The AI model sees masked text only, and can never say yes for a customer.
- **Knows when to stop:** one reminder, then a person.

## How well does it work?
A pass means the TMS ended in the right state, not that the words looked right.

| Conversations | Passed | Notes |
|---|---|---|
| 300 samples from the pack | **300** | We could see these while building |
| Blind set 1, first run | 76 of 120 (63%) | Written by an AI that never saw our code, committed before we ran it |
| Blind set 2, first run | 104 of 120 (87%) | New chats, after fixing what set 1 showed us |
| Blind set 3, first run | 100 of 120 (83%) | New chats, after fixing what set 2 showed us |
| **Blind set 4, first run, live** | **54 of 60 (90%)** | New chats on the live site and the real TMS, with Gemini reading the unclear ones |

Sets 1 to 3 used **rules only**, so they show the floor if Gemini is down. Four of the six misses in set 4 were a stray word in an address, such as "opposite Bharat Petrol Bunk" saved as the landmark. All the sets pass fully now, but we have seen them, so that no longer tells you much. Misses mostly mean the agent asks again, because nothing is written without a clear yes.

```bash
python -m scripts.run_eval                                  # the 300 samples
python -m scripts.run_eval --dataset evals/blind3.jsonl     # any other set, no keys needed
python -m scripts.live_eval https://raseed-pi.vercel.app evals/blind4.jsonl   # live, with Gemini
```

## Run it
Needs Python 3.11 or newer. No keys needed: this starts the app with a fake TMS that can fail on purpose.

```bash
pip install -r requirements-dev.txt
python -m scripts.run_demo      # http://127.0.0.1:8000
pytest -n auto
```

Against the real sandbox, copy `.env.example` to `.env`, then run `python -m scripts.create_tenant` for a TMS key. To check a running deployment end to end on the real TMS:

```bash
python -m scripts.live_smoke https://your-app.vercel.app
```

## Grader endpoints
On when `EVAL_ENABLED=true`:

- `POST /api/eval/conversations` with `{"awb", "tms_api_key"}`
- `POST /api/eval/conversations/{id}/messages` with `{"text"}`

If the TMS key runs out of its 30 requests a minute, a reply waits for the next minute instead of failing.

## Read more
- [Discovery note](docs/discovery.md): users, metrics, scope, risks
- [How it works](docs/architecture.md): one turn, one write, TMS findings, trade-offs and known limits
