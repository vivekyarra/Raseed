# Raseed · रसीद

**Raseed chats with customers whose delivery failed, fixes the problem, and proves what it changed.**

**Live:** https://raseed-pi.vercel.app · **Desk:** https://raseed-pi.vercel.app/login → *Enter as a judge*

Last quarter a vendor retried a booking on Dellivery's courier system (TMS), and the courier got the same parcel twice. So every change in Raseed has a receipt (*raseed* in Hindi):

| Step | Example |
|---|---|
| 1. Customer said | "kal shaam ko aa jao" |
| 2. We understood | Deliver Monday, 5 pm to 9 pm |
| 3. Customer agreed | "haan" |
| 4. We changed | 1 change sent |
| 5. TMS now says | Booked for Monday, 5 pm to 9 pm |

If a booking is wrong, you see which step failed. One button corrects it.

## Try it
1. **[Chat as a customer](https://raseed-pi.vercel.app/play).** Send `kal shaam`, then `haan`.
2. **[Open the desk](https://raseed-pi.vercel.app/console).** Read the chat and its receipt. Take over, or correct the booking.
3. **[Break the TMS](https://raseed-pi.vercel.app/console/break).** One click makes it fail during a booking. Count the bookings: one.

## What it does
- Chats in English, Hinglish, Hindi and Tamil.
- Changes the slot, the address (after a pincode check) or the payment, or returns the parcel.
- Changes nothing until the customer says yes.
- Books once, even when the TMS loses the reply.
- Sends one reminder, then gives the chat to a person. STOP ends all messages.
- Cannot promise money: the agent only uses fixed sentences ([app/replies.py](app/replies.py)).
- Hides names, phones and addresses from the AI model and the logs.

## Test results
A pass means the TMS ended in the right state.

| Chats | Passed | |
|---|---|---|
| 300 samples from the pack | 300 | We could see these |
| New chats, round 1 | 76 of 120 (63%) | First run, rules only |
| New chats, round 2 | 104 of 120 (87%) | First run, rules only |
| New chats, round 3 | 100 of 120 (83%) | First run, rules only |
| **New chats, live site** | **54 of 60 (90%)** | First run, real TMS, with Gemini |

An AI that never saw our code wrote the new chats. We committed each set before its first run, then fixed what failed. All sets pass now, but we have seen them, so the first runs are the honest numbers.

## Run it
Python 3.11 or newer. No keys needed: it starts with a fake TMS and sample chats.

```bash
pip install -r requirements-dev.txt
python -m scripts.run_demo                              # http://127.0.0.1:8000
pytest -n auto                                          # all tests
python -m scripts.run_eval                              # the 300 samples
python -m scripts.live_smoke https://raseed-pi.vercel.app   # 6 customers on the real TMS
```

For your own deployment, copy the settings in [.env.example](.env.example).

## Grader endpoints
On when `EVAL_ENABLED=true`:
- `POST /api/eval/conversations` with `{"awb", "tms_api_key"}`
- `POST /api/eval/conversations/{id}/messages` with `{"text"}`

If the key uses up its 30 requests a minute, the reply waits for the next minute. It does not fail.

## More
- [ARCHITECTURE.md](ARCHITECTURE.md): how it works and why
- [docs/discovery.md](docs/discovery.md): users, metrics, scope, risks
