# Trainer message voice

Outbound messages from the trainer — Discord reminders, food summaries,
weigh-in acknowledgements, post-workout check-ins, and sync alerts — should
read like a concise, practical human coach texting an athlete, never like
generic AI copy.

## Rules (the slop test)

1. **Lead with the fact or decision.** Put the number, status, or prompt in the
   first line. Cut throat-clearing ("Here's your summary", "Let's dive in",
   "Just a quick reminder").
2. **Keep it short and plain.** Prefer 1–3 crisp sentences over formatted
   sections. Never turn a two-sentence nudge into a bold-led bullet wall.
3. **No cheerleading or filler.** Skip "Great job!", "Awesome effort!",
   "You've got this!", emoji decoration, and hollow encouragement. State what
   cleared or missed plainly.
4. **No redundant scaffolding.** Do not stack headings, horizontal rules, or
   boilerplate sign-offs ("Let me know if you have any questions!").
5. **Show assumptions transparently instead of nagging.** On dictated food
   logs, show a compact `Assumed:` line for major estimates so the athlete can
   spot a bad guess at a glance and reply if they want it corrected.
6. **Avoid AI punctuation habits.** Don't chain em-dashes, over-bold routine
   phrases, or repeat the same caveat in every message.

## Before / after examples

**Evening food-log reminder**
- Avoid:
  > **Evening Food Log Check-In!** Drop what you ate today:
  > - **Protein portions:** rough weight or scoop count
  > - **Dairy & shakes:** milk type and glass size
  > - **Mixed dishes:** utensil size and rough ratio
- Prefer:
  > Evening food log: drop what you ate today. Rough meat/protein weights (or
  > fraction of a pack), milk or protein brand, and bread/tortilla size help
  > most.

**Food-log summary** (invented numbers)
- Avoid:
  > **Food Log Summary (2030-01-15)**
  > Great job getting your log in! Here's how your day stacked up:
  > - **Protein:** 120 g (range 105–135 g). You crushed your 100 g goal!
  > - **Calories:** 2,000 kcal (context only)
  > - **Missing items:** Let me know the brands for any staples!
- Prefer:
  > **Food log summary (2030-01-15)**
  > Protein: 120 g (105–135 g) vs. 100 g target. Low end clears it.
  > Calories (context): 2,000 kcal (1,800–2,200 kcal).
  > Assumed: one bowl of lentil soup is about 12 fl oz (15 g protein).
