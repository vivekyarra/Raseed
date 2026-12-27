# Discovery note: NDR rescue pilot for Dellivery

*Sources: client brief, kick-off call, the 2,000 NDR events in the pack, and our own tests against the TMS sandbox.*

## The problem in one line
A failed cash-on-delivery attempt becomes a return because nobody reaches the customer in time. Each return costs the brand ₹150 to ₹200.

## Who we are building for
| Person | What they need |
|---|---|
| **Customer** at the door | Answer once, in their own language, and have it stick |
| **Fatima's NDR desk** (40 people) | See only the chats that need a person, and take over cleanly |
| **Ritu**, head of last mile | RTO rate, rescues, cost per rescue under ₹10 |
| **Karan**, TMS | No double bookings, 30 requests a minute respected |
| **Legal** | STOP is permanent. No phone or address in third-party AI logs |

## Today
Courier marks an NDR → it lands in a spreadsheet → the desk phones the customer → about 35% are reached, usually after the parcel is already marked for return.

## What the 2,000 events say
| Reason | Share | What usually fixes it |
|---|---|---|
| Not reachable | 38% | A new slot |
| Address issue | 23% | House number, landmark or pincode, **then** a slot |
| Asked to come later | 14% | A new slot |
| Refused | 13% | Half say "not ordered": check once, then return |
| No cash ready | 12% | Payment link, **then** a slot |

- **31% have no preferred language**, so we detect it from the first reply.
- Fixing an address or sending a payment link does not schedule a delivery in the TMS. The parcel stays failed. So we always continue to a slot, and **we do not count an address fix as a rescue.**

## Success metrics
| Metric | Today | 4-week target | Measured from |
|---|---|---|---|
| RTO rate, pilot brands | 31% | under 24% | TMS final status, against a holdout group |
| Re-attempt success | not tracked | above 70% | Courier scan after our booking |
| Median time to resolve | not tracked | under 2 hours | NDR time to verified booking |
| Customers contacted within 30 minutes | not tracked | above 95% | NDR time to first message |
| Cost per rescue | not tracked | under ₹10 | Logged model tokens, messages and desk time |
| Double bookings, messages after STOP, promises of money | at least one incident each for bookings and discounts | **0** | Nightly audit against the TMS timeline |

The last row is the one that ends the pilot if it goes wrong.

## Scope
**In:** chat in English, Hinglish, Hindi and Tamil. New slot, address fix with pincode check, switch to online payment, return, opt-out. TMS write-back with proof. Desk console with takeover. One reminder. Browser voice call.

**Out, and why:**
| Left out | Reason |
|---|---|
| Real WhatsApp numbers | Needs template approval by Meta; the web chat uses the same engine |
| Refunds, discounts, complaints | Nobody may promise money. These go to the desk |
| Changing courier routes | Belongs to the TMS |
| Predicting who will refuse | Needs outcome data the pilot will create |

## Risks
| Risk | What we do |
|---|---|
| A lost TMS reply causes a double booking | Save the decision first, one key per decision, read the shipment before any retry |
| We misread a customer | Nothing is written without an explicit yes to a full read-back |
| We cannot understand someone | Repeat the question once, then hand over after three tries |
| TMS outage | The decision stays saved and is finished later. We never say "booked" early |
| Rescue numbers flatter us | Holdout group from day one; agreed, booked and delivered are reported separately |

## Assumptions to check with Ritu in week 1
1. Is a return final once confirmed? The TMS would accept a re-attempt afterwards. We block it and send it to the desk.
2. Which hours may we message? We assume 9 am to 8 pm.
3. Does "opted out" cover the phone number across all brands? We assume yes.
4. Can we get delivered / not delivered scans? Without them, re-attempt success cannot be measured.
