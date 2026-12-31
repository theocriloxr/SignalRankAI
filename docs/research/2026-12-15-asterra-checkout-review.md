# Asterra Sessions checkout: what to borrow (15 Dec 2026)

Source: https://asterramembers.com/checkout, read 15 Dec 2026. This is a single-product
gold page (XAUUSD 5m, TradingView indicator + MT5 EA). These are notes, not a design
change. Pricing and refund terms are the owner's decision.

## What the page does

| Element | Asterra | SignalRankAI today |
|---|---|---|
| Plans | Two only: $50/month ("50% off", later $100) or $150 lifetime | Tiered plans (Free/Premium/VIP) |
| Renewal shown at the button | "Renews at $50/month. Cancel anytime." and the price after the discount | Billing page explains renewal elsewhere |
| Payment trust | "Secure checkout with Stripe" next to the button | Paystack checkout, not named at the button |
| After payment | "Access link sent by email after payment." | Not stated before payment |
| Refund | A named, conditional 30-day policy on the page: refund of the membership if the EA makes no profit in 30 days; "Trading losses are never reimbursed." | Refund *review* ticket inside Billing (`RefundRequest`), no stated policy before purchase |
| How it works | Four numbered steps: spot setup, see plan, automate entry, manage exit | Spread across marketing pages |
| Strategy transparency | Five named setups with their UTC windows and a one-line rule each | Strategy names on cards; no public catalogue |
| Practice first | "One demo key and one real-account key"; demo first is recommended | Paper desk exists |
| FAQ next to the price | Six questions: platforms, phone, access, practice, market, cancellation | FAQ on a separate page |
| Risk text | "Historical simulations and illustrative screens do not predict future results. Broker prices and TradingView signals can differ." | Risk disclosures exist on legal pages |
| Urgency | "3 spots left" / "2 spots left" counters | None |

## Worth adopting

1. **At the pay button:** show what happens next ("Access starts as soon as Paystack confirms;
   the receipt arrives by email"), the renewal price and "Cancel anytime in Billing". Name Paystack.
2. **A plain refund statement before purchase.** One line on what is and is not refundable.
   Say outright that trading losses are never covered. The terms are the owner's call; the
   current refund-review ticket could stay as the mechanism.
3. **A short FAQ beside the plans**, answering the questions buyers actually ask: which markets
   and timeframes, phone vs desktop, how delivery works (Telegram/web/email), practising on
   paper first, and cancellation.
4. **A public strategy catalogue** (name, market, timeframe, one-line rule), e.g. "ICC + Desk
   Call: 5m, enters on the break after a pullback, only in the desk's direction, stop beyond the
   pullback, target 2R". This must stay honest: show tracked results only where there is a
   sample, and use the same risk wording.
5. **"Practise first" as a step in the flow:** point new members to the paper desk before
   live alerts.

## Not to copy

- **Scarcity counters** ("3 spots left") on a digital subscription. Unless the limit is real and
  enforced, this is a dark pattern, and it conflicts with the evidence-first positioning.
- **A refund conditioned on the EA's profit.** It ties the refund to trading results and invites
  disputes over what "use" means. A time-based refund is simpler, if any is offered.
- **"50% off" against a list price** nobody has paid. It needs a real prior price to be honest.

## Next step

Items 1, 3 and 5 are copy and layout changes in `frontend/src/components/BillingCenter.tsx`
and the pricing page. Items 2 and 4 need the owner's terms and a decision on which results to publish.
