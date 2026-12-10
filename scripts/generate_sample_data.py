"""Generate the sample "Meet Recordings" folder + Airtable payments CSV.

Company in the sample: Brightlane Coaching (fictional) sells business coaching
to freelancers and small service businesses:
    Starter Kit        $497    self-paced course
    Pro Accelerator    $1,997  12-week group coaching (or 3 x $697)
    Elite Mentorship   $4,997  12 weeks of 1:1 coaching

Output (sample_data/):
    meet_recordings/<title> - Transcript.txt   Meet-style transcript (most calls)
    meet_recordings/<title>.mp3                call recording (TTS) – 3 calls have ONLY audio -> Whisper
    meet_recordings/<title>.meta.json          calendar details (organiser, attendees, emails)
    airtable_payments.csv                      rows for the Airtable "Payments" table
    demo_new_payment.csv                       the payment you add live in the demo video

Usage:
    python scripts/generate_sample_data.py                 # transcripts + audio for the Whisper-only calls
    python scripts/generate_sample_data.py --audio all     # also create a recording for every call (slower)
    python scripts/generate_sample_data.py --audio none
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "sample_data"
REC = OUT / "meet_recordings"
DOMAIN = "brightlane-demo.com"

REPS = {
    "JC": ("John Carter", "en-US-GuyNeural"),
    "SM": ("Sarah Mitchell", "en-US-JennyNeural"),
    "PS": ("Priya Sharma", "en-IN-NeerjaNeural"),
    "DK": ("David Kim", "en-US-ChristopherNeural"),
    "ER": ("Emily Rodriguez", "en-US-MichelleNeural"),
    "ML": ("Marcus Lee", "en-US-EricNeural"),
}
PROSPECT_VOICES = {"m": ["en-GB-RyanNeural", "en-US-RogerNeural", "en-AU-WilliamNeural"],
                   "f": ["en-GB-SoniaNeural", "en-US-EmmaNeural", "en-AU-NatashaNeural"]}


@dataclass
class Spec:
    when: str  # "2026-11-16 15:00" (UTC)
    rep: str
    name: str
    email: str
    gender: str
    business: str
    revenue: str
    pain: str
    goal: str
    scenario: str  # see build_dialogue
    variant: str  # won | lost | follow | verbal | first | second
    payment: dict | None = None  # {"date", "amount", "product", "email"?, "name"?, "status"?}
    audio_only: bool = False
    kind: str = "Discovery Call"
    extra: dict = field(default_factory=dict)


PRO, ELITE, STARTER = "Pro Accelerator", "Elite Mentorship", "Starter Kit"

CALLS: list[Spec] = [
    Spec("2026-11-16 15:00", "JC", "Mark Johnson", "mark.johnson@gmail.com", "m",
         "a wedding photography studio", "$6,000", "I'm booked solid in summer and then make almost nothing from November to March",
         "Even out the year so winter isn't a panic", "pricing", "won",
         {"date": "2026-11-16", "amount": 697, "product": f"{PRO} (1 of 3)", "email": "Mark.Johnson@gmail.com "}),
    Spec("2026-11-16 17:00", "SM", "Olivia Bennett", "olivia.bennett@example.com", "f",
         "an interior design studio", "$9,000", "I'm doing all the sales myself and I'm drowning",
         "Hire a junior designer and step back from day-to-day work", "approval", "first",
         extra={"partner": "husband", "pron": "he", "followup": "next Monday"}),
    Spec("2026-11-17 14:00", "PS", "Ravi Patel", "ravi.patel@example.com", "m",
         "a bookkeeping practice", "$12,000", "most of my leads come from one referral partner and that's risky",
         "Get a steady flow of leads I control", "competitor", "lost",
         extra={"competitor": "GrowthPath Academy", "cprice": "$990"}),
    Spec("2026-11-17 16:30", "DK", "Jessica Moore", "jess.moore@outlook.com", "f",
         "a Pilates studio", "$18,000", "we're at capacity on weekday evenings but empty during the day",
         "Open a second location next year", "none", "won",
         {"date": "2026-11-17", "amount": 4997, "product": ELITE}, extra={"plan": ELITE}),
    Spec("2026-11-18 15:00", "ER", "Carlos Diaz", "carlos@diazfitness.example.com", "m",
         "a personal training business", "$7,500", "I can't take on more clients without working weekends",
         "Move half my clients to online coaching", "timing", "follow",
         extra={"busy": "January is my busiest month with all the New Year sign-ups", "when": "February",
                "followup": "the first week of February"}),
    Spec("2026-11-18 18:00", "ML", "Hannah Brooks", "hannah.brooks@gmail.com", "f",
         "a brand design freelance business", "$5,000", "I keep undercharging and saying yes to every project",
         "Raise my prices and work with fewer, better clients", "trust", "verbal",
         {"date": "2026-11-19", "amount": 1997, "product": PRO, "email": "hello@hannahbrooksdesign.example.com"}),
    Spec("2026-11-19 15:00", "JC", "Tyler Reed", "tyler.reed@example.com", "m",
         "a mobile car detailing business", "$3,500", "I spend more time quoting than detailing",
         "Get to $10k a month and hire a second detailer", "pricing", "lost",
         extra={"expense": "the van's transmission"}),
    Spec("2026-11-20 16:00", "SM", "Natalie Cruz", "natalie.cruz@example.com", "f",
         "a marketing agency for dentists", "$25,000", "my team depends on me for every client decision",
         "Build a leadership team so I can take a real holiday", "features", "won",
         {"date": "2026-11-20", "amount": 4997, "product": ELITE}),
    Spec("2026-11-23 15:00", "SM", "Olivia Bennett", "olivia.bennett@example.com", "f",
         "an interior design studio", "$9,000", "I'm doing all the sales myself and I'm drowning",
         "Hire a junior designer and step back from day-to-day work", "approval", "second",
         {"date": "2026-11-24", "amount": 1997, "product": PRO},
         kind="Follow-up Call", extra={"partner": "husband", "pron": "he", "partner_name": "James"}),
    Spec("2026-11-23 17:00", "PS", "Ahmed Khan", "ahmed.khan@example.com", "m",
         "a web development freelance business", "$4,000", "my income swings wildly from month to month",
         "Get two retainer clients so I have a stable base", "pricing", "won_starter",
         {"date": "2026-11-23", "amount": 497, "product": STARTER}),
    Spec("2026-11-24 14:00", "DK", "Brian Foster", "brian.foster@example.com", "m",
         "a side project selling handmade furniture", "a few hundred dollars", "I haven't really got paying clients yet",
         "Quit my warehouse job eventually", "not_a_fit", "lost", audio_only=True),
    Spec("2026-11-24 16:00", "ER", "Megan Price", "megan.price@gmail.com", "f",
         "a copywriting business", "$6,500", "I'm stuck trading hours for money",
         "Productise my services into packages", "pricing", "verbal",
         {"date": "2026-11-27", "amount": 1997, "product": PRO, "status": "Refunded"}),
    Spec("2026-11-25 15:00", "ML", "Kevin O'Brien", "kevin.obrien@example.com", "m",
         "a landscaping company", "$30,000", "winter is coming and my crew will be idle",
         "Add snow removal contracts", "timing", "lost",
         extra={"busy": "we're about to start the holiday lighting installs", "when": "spring", "followup": "March"}),
    Spec("2026-11-30 15:00", "JC", "Laura Chen", "laura.chen@example.com", "f",
         "an online tutoring business", "$8,000", "parents find me through word of mouth only",
         "Fill the two new tutors' schedules", "trust", "verbal",
         {"date": "2026-12-01", "amount": 1997, "product": PRO}),
    Spec("2026-11-30 17:00", "PS", "Sophie Walsh", "sophie.walsh@example.com", "f",
         "a boutique event planning company", "$14,000", "my business partner and I disagree on where to grow",
         "Focus on corporate events", "approval", "first",
         extra={"partner": "business partner", "pron": "she", "followup": "Thursday next week"}),
    Spec("2026-12-01 14:00", "DK", "Ethan Parker", "ethan.parker@example.com", "m",
         "a video production studio", "$11,000", "we live from project to project with no pipeline",
         "Land two retainer clients by spring", "pricing", "won",
         {"date": "2026-12-01", "amount": 697, "product": f"{PRO} (1 of 3)"}),
    Spec("2026-12-01 16:00", "SM", "Grace Hall", "grace.hall@example.com", "f",
         "a nutrition coaching practice", "$7,000", "I post on Instagram every day and get no clients from it",
         "Build a referral system with local gyms", "competitor", "won",
         {"date": "2026-12-02", "amount": 1997, "product": PRO},
         extra={"competitor": "Coach Scale Pro", "cprice": "$1,200"}),
    Spec("2026-12-02 15:00", "ER", "Rachel Adams", "rachel.adams@example.com", "f",
         "a pet grooming salon", "$9,500", "staff turnover keeps killing my growth",
         "Keep my groomers for longer than six months", "pricing", "lost",
         extra={"expense": "two new grooming tables"}),
    Spec("2026-12-03 16:00", "ML", "Victor Nguyen", "victor.nguyen@example.com", "m",
         "an IT support company for small offices", "$20,000", "I'm the bottleneck on every sales call",
         "Train someone else to sell", "features", "follow", audio_only=True),
    Spec("2026-12-04 15:00", "JC", "Ben Murphy", "ben.murphy@example.com", "m",
         "a plumbing business", "$16,000", "I get lots of small emergency jobs but no big renovation work",
         "Win more bathroom renovation projects", "approval", "first",
         extra={"partner": "wife", "pron": "she", "followup": "Tuesday"}),
    Spec("2026-12-07 15:00", "JC", "Chloe Martin", "chloe.martin@example.com", "f",
         "a social media management agency", "$10,000", "clients keep asking for discounts",
         "Raise prices by 30 percent without losing clients", "pricing", "won",
         {"date": "2026-12-07", "amount": 697, "product": f"{PRO} (1 of 3)"}),
    Spec("2026-12-07 17:00", "SM", "Isabella Ross", "isabella.ross@example.com", "f",
         "a yoga retreat business", "$13,000", "bookings for next year are slower than usual",
         "Sell out three retreats in 2027", "timing", "won",
         {"date": "2026-12-08", "amount": 1997, "product": PRO},
         extra={"busy": "December is chaos with the holiday retreat", "when": "January", "followup": "January"}),
    Spec("2026-12-08 14:00", "PS", "Daniel Wright", "daniel.wright@example.com", "m",
         "a home renovation company", "$40,000", "I'm still doing every estimate myself on weekends",
         "Get my weekends back", "none", "verbal", extra={"plan": PRO}),
    Spec("2026-12-08 16:00", "DK", "Fiona Reilly", "fiona.reilly@example.com", "f",
         "a hair salon", "$15,000", "my calendar has gaps every Tuesday and Wednesday",
         "Fill the quiet days", "trust", "lost"),
    Spec("2026-12-09 15:00", "ER", "Omar Haddad", "omar.haddad@example.com", "m",
         "a translation agency", "$9,000", "AI tools are pushing my prices down",
         "Move into higher-value certified translation work", "competitor", "follow", audio_only=True,
         extra={"competitor": "a local business mentor", "cprice": "$600 a month"}),
    Spec("2026-12-09 17:00", "JC", "Noah Simmons", "noah.simmons@example.com", "m",
         "a dog walking business", "$2,500", "I can only walk so many dogs a day",
         "Hire two walkers", "pricing", "lost", extra={"expense": "my car insurance"}),
    Spec("2026-12-10 14:00", "ML", "Zara Ali", "zara.ali@example.com", "f",
         "an Etsy jewellery shop", "$3,000", "I don't know how to get wholesale customers",
         "Get stocked in five local boutiques", "none", "won_starter",
         {"date": "2026-12-10", "amount": 497, "product": STARTER}, extra={"plan": STARTER}),
    Spec("2026-12-10 16:00", "SM", "Liam Walker", "liam.walker@example.com", "m",
         "an accounting firm", "$35,000", "we lose good clients to bigger firms",
         "Niche down into restaurants", "approval", "first",
         extra={"partner": "co-founder", "pron": "he", "followup": "Monday"}),
]

# Payments not linked to any call (e.g. website checkouts) – shown as "unlinked" in the dashboard
EXTRA_PAYMENTS = [
    {"name": "Paul Rivera", "email": "paul.rivera@example.com", "date": "2026-11-21", "amount": 497, "product": STARTER},
    {"name": "Anna Schmidt", "email": "anna.schmidt@example.com", "date": "2026-12-03", "amount": 497, "product": STARTER},
    {"name": "Leo Grant", "email": "leo.grant@example.com", "date": "2026-12-05", "amount": 1997, "product": PRO},
]
# Added live during the demo video -> Daniel Wright's call flips to closed
DEMO_PAYMENT = {"name": "Daniel Wright", "email": "daniel.wright@example.com", "date": "2026-12-11",
                "amount": 1997, "product": PRO}


# --------------------------------------------------------------------------- dialogue


def build_dialogue(s: Spec, rng: random.Random) -> list[tuple[str, str]]:
    rep = REPS[s.rep][0]
    rf, pf = rep.split()[0], s.name.split()[0]
    x = s.extra
    R = lambda t: ("R", t)  # noqa: E731
    P = lambda t: ("P", t)  # noqa: E731
    d: list[tuple[str, str]] = []

    if s.kind == "Follow-up Call":
        d += [
            R(f"Hi {pf}, good to see you again. And this must be {x['partner_name']}?"),
            P(f"Yes, {x['partner_name']} is here with me. I told him everything about our last call."),
            R(f"Great. {x['partner_name']}, I know you probably have some questions, so fire away."),
            P(f"His main question was whether it works for a studio our size, and what happens if we don't see results."),
            R("Totally fair. Most of our Pro clients are between five and twenty thousand a month, exactly your range. "
              "One interior designer we worked with went from doing all her own sales to hiring a junior in ten weeks."),
            P("And the money? We want to be careful before the new year."),
            R("The program is $1,997, or three payments of $697. And there's a 14-day refund if the first two modules aren't right for you."),
            P("We talked about it last night. If we can start in December, we're in. James agrees it's worth it."),
            R("Perfect. You can start this week. I'll send the checkout link to your email."),
            P("I'll pay tomorrow morning from the business account, that's easier for our bookkeeping."),
            R("No problem at all. I'll reserve your spot and send the onboarding details once the payment comes through."),
            P("Sounds good. Thank you for being so patient with us."),
        ]
        return d

    # --- opening + discovery
    opener = rng.choice([
        [R(f"Hi {pf}, thanks for jumping on. Can you hear me okay?"), P("Yep, loud and clear. Thanks for making the time."),
         R("Of course. I saw you booked after the webinar. Before I tell you anything about Brightlane, tell me about your business.")],
        [R(f"Hey {pf}, {rf} here from Brightlane. How's your day going?"), P("Busy, but good. I've been looking forward to this."),
         R("Me too. So, to make this useful for you, can you give me a quick picture of where your business is right now?")],
        [R(f"Hi {pf}! Thanks for filling in the application form. I read through it, but I'd love to hear it in your words."),
         P("Sure, happy to."), R("So what does the business look like today?")],
    ])
    d += opener
    d += [
        P(f"So I run {s.business}. We're doing roughly {s.revenue} a month at the moment."),
        R("Nice. And what made you book this call now, rather than six months ago?"),
        P(f"Honestly, {s.pain}."),
        R("Got it. If we fast forward twelve months and it went really well, what does that look like?"),
        P(f"{s.goal}. That's the big one."),
        R("And what have you tried so far to get there?"),
        P(rng.choice([
            "I've watched a lot of YouTube and bought a couple of cheap courses, but I never implement anything.",
            "I tried running some ads myself, but I burned through about a thousand dollars and got nothing.",
            "Mostly just working harder, to be honest. Longer hours.",
        ])),
        R("That's really common. Okay, let me explain how we could help."),
    ]

    plan = x.get("plan", PRO)
    if s.scenario != "not_a_fit":
        d += [R(
            "Our Pro Accelerator is a twelve-week program: a weekly live group coaching call, our client acquisition "
            "playbook, done-with-you sales scripts, and we review your actual proposals and pricing. The investment is "
            "$1,997, or three payments of $697. We also have the Starter Kit at $497 which is the self-paced version, "
            "and Elite Mentorship at $4,997 which is one-to-one coaching."
        )]

    # --- objection handling
    sc, v = s.scenario, s.variant
    if sc == "pricing":
        if v in ("won", "verbal"):
            d += [P("It sounds great, but $1,997 is a lot for me right now. Cash flow is tight this month."),
                  R("I hear you. Is it the total amount, or the timing of the cash?"),
                  P("Mostly the timing. I don't want to drop two grand in one go."),
                  R("That's really common. The payment plan is three payments of $697, one a month. "
                    "Most people earn the first payment back from the pricing module alone."),
                  P("Three payments, okay. That I can manage.")]
        elif v == "won_starter":
            d += [P("Honestly, $1,997 is more than I can spend right now. Is there something smaller to start with?"),
                  R("Yes, the Starter Kit at $497. You get the full playbook and templates, just without the live coaching."),
                  P("That works. I'd rather start small and upgrade later if it works for me.")]
        else:
            d += [P(f"I'll be straight with you, $1,997 is way outside what I can spend right now."),
                  R("Understood. What budget did you have in mind?"),
                  P(f"Maybe a few hundred dollars. I just had to pay for {x.get('expense', 'some repairs')}."),
                  R("There's the Starter Kit at $497. It's self-paced, no coaching calls."),
                  P("Even that's a stretch this month, and without the coaching I don't think I'd follow through."),
                  R("That's fair. Would it help if I checked back in a couple of months?"),
                  P("Maybe. Keep my email, but I'm going to pass for now. The price is just too high for me at the moment.")]
    elif sc == "timing":
        d += [P(f"This all makes sense, but the timing is bad. {x['busy'][0].upper() + x['busy'][1:]}."),
              R("How many hours a week do you think you could give it?"),
              P(f"Right now, maybe one. I really wouldn't have time to do the work until {x['when']}.")]
        if v == "won":
            d += [R(f"What if you join now and start properly in {x['when']}? You keep the current price, and the price goes up on January first."),
                  P("Oh, so I'd lock in the price and just start the modules later?"),
                  R("Exactly. And you can watch the first module over the holidays if you get a quiet evening."),
                  P("Okay, that changes things. Let's do that.")]
        elif v == "follow":
            d += [R(f"Would it make sense to talk again in {x['when']} when things calm down?"),
                  P(f"Yes, let's do that. Can you put something in for {x['followup']}?"),
                  R(f"Done. I'll send an invite for {x['followup']}.")]
        else:
            d += [R("Is there any way to make a couple of hours a week work?"),
                  P(f"Not really. I'd rather not start something I can't finish. Let's leave it for now, maybe {x['when']}."),
                  R("Understood. I'll leave it with you then.")]
    elif sc == "approval":
        if v == "first":
            d += [P(f"I like it, but I can't make a decision like this without talking to my {x['partner']}. "
                    "We make all the big money decisions together."),
                  R(f"Totally respect that. What do you think {x['pron']} will ask?"),
                  P("Probably whether it really works for a business our size, and whether we can afford it right now."),
                  R(f"Would it help if {x['pron']} joined a quick call with us? I can walk through the numbers."),
                  P(f"Yes, that would help. Can we do {x['followup']}?"),
                  R(f"{x['followup'][0].upper() + x['followup'][1:]} works. I'll send the invite to both of you.")]
    elif sc == "competitor":
        d += [P(f"To be honest, I'm also talking to {x['competitor']}. Their program is cheaper, about {x['cprice']}."),
              R("Good that you're comparing. What do they include?"),
              P("Mostly videos and an online group, I think. I'm not sure how much live help you get."),
              R("That's the main difference. With us you get weekly live coaching and we review your actual proposals and pricing.")]
        if v == "won":
            d += [P("The proposal reviews are honestly what I need most. I've lost three big clients at the proposal stage."),
                  R("Then that alone should pay for the program."),
                  P("Okay. I'll go with you.")]
        elif v == "follow":
            d += [P("I need to compare them side by side before I decide. Can we talk again next week?"),
                  R("Of course. I'll send you a comparison sheet and book us in for next Wednesday.")]
        else:
            d += [P(f"I think I'll go with {x['competitor']} for now. It's cheaper, and I can always upgrade later."),
                  R("I understand. If it doesn't work out, my door is open."),
                  P("Thanks, I appreciate that.")]
    elif sc == "trust":
        d += [P("I'm a bit sceptical, honestly. I paid for a coaching program last year and it was all fluff."),
              R("Sorry to hear that. What was missing?"),
              P("No accountability, and the advice was really generic. How do I know this is different?"),
              R("Fair question. Two quick examples: a designer who raised her prices by forty percent in eight weeks, and a "
                "tutoring company that went from four to eleven tutors. I can connect you with either of them.")]
        if v in ("won", "verbal"):
            d += [P("The tutoring one is basically my situation. And there's a refund period?"),
                  R("Fourteen days, no questions asked."),
                  P("Okay. That makes me feel a lot better about it.")]
        else:
            d += [P("I appreciate it, but I've been burned before. I'm not ready to trust another program right now."),
                  R("I completely understand. Would it help to talk to one of those clients first?"),
                  P("Maybe later. For now I'm going to say no.")]
    elif sc == "features":
        d += [P("What I really need is someone looking at my specific business one-on-one. Group calls don't work well for me."),
              R("Then Elite Mentorship is probably the better fit. It's a weekly one-to-one call with a senior coach for twelve weeks, $4,997.")]
        if v == "won":
            d += [P("That's exactly what I want. Let's do Elite.")]
            plan = ELITE
        else:
            d += [P("That's a big jump in price. Let me think about whether the group program could work without the one-to-one."),
                  R("Sure. Shall we talk again next week once you've had time to think?"),
                  P("Yes, next week works.")]
    elif sc == "not_a_fit":
        d += [R("Can I ask, how many paying clients have you had in the last three months?"),
              P("Honestly, two or three. It's still a side thing while I work full time."),
              R("Thanks for being honest. I don't think our programs are right for you yet. They're built for people already doing "
                "at least five thousand a month. I'd start with our free YouTube series and come back when you have steady clients."),
              P("That's fair. I appreciate you not just trying to sell me something.")]
    elif sc == "none":
        d += [P(f"Honestly, I've watched the webinar twice and I'm pretty sold. I mainly wanted to check that {plan} is right for me."),
              R(f"Based on what you've told me, {plan} is a good fit.")]

    # --- close
    if v in ("won", "won_starter") or (sc == "none" and v == "won"):
        d += [R(f"Great. I'm sending the checkout link for {plan if v != 'won_starter' else STARTER} to {s.email} right now."),
              P("Got it. Okay, paying now. Done, I just got the confirmation email."),
              R("Welcome to Brightlane! You'll get your onboarding email within the hour."),
              P("Thanks, I'm excited to get started.")]
    elif v == "verbal":
        when = "on Friday when I get paid" if sc == "none" else "tomorrow"
        d += [P(f"Yes, I'm in. I'll pay {when}, is that okay?"),
              R(f"Of course. I'll send the link to {s.email} and hold your spot."),
              P("Perfect, thank you.")]
    elif v in ("lost",) and sc != "not_a_fit":
        d += [R(f"Thanks for your time today, {pf}. Good luck with everything."), P("Thanks, you too.")]
    else:
        d += [R(f"Thanks {pf}, talk soon."), P("Thanks, bye.")]
    return d


def transcript_text(title: str, s: Spec, start: datetime, dialogue) -> str:
    rep = REPS[s.rep][0]
    lines = [f"{title} - Transcript", f"{start:%b %d, %Y}", "", f"Attendees: {rep}, {s.name}", "", "Transcript", ""]
    t = 5
    for i, (who, text) in enumerate(dialogue):
        if i % 6 == 0:
            lines.append(f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}")
        lines.append(f"{rep if who == 'R' else s.name}: {text}")
        t += 20 + len(text) // 6 * 3
    return "\n".join(lines) + "\n"


async def tts(dialogue, rep_voice: str, prospect_voice: str, path: Path) -> None:
    import edge_tts

    sem = asyncio.Semaphore(6)

    async def one(text: str, voice: str) -> bytes:
        async with sem:
            buf = b""
            async for chunk in edge_tts.Communicate(text, voice).stream():
                if chunk["type"] == "audio":
                    buf += chunk["data"]
            return buf

    parts = await asyncio.gather(*(one(t, rep_voice if w == "R" else prospect_voice) for w, t in dialogue))
    path.write_bytes(b"".join(parts))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", choices=["whisper-only", "all", "none"], default="whisper-only")
    args = ap.parse_args()

    if REC.exists():
        shutil.rmtree(REC)
    REC.mkdir(parents=True)
    payments = []
    audio_jobs = []

    for i, s in enumerate(CALLS, 1):
        rng = random.Random(i * 7919)
        start = datetime.fromisoformat(s.when)
        rep_name = REPS[s.rep][0]
        title = f"Brightlane {s.kind} - {s.name} ({start:%Y-%m-%d %H:%M} GMT)"
        dialogue = build_dialogue(s, rng)
        duration = rng.randint(24, 48)
        meta = {
            "meeting_title": title.split(" (")[0],
            "start_time": start.isoformat() + "Z",
            "end_time": (start + timedelta(minutes=duration)).isoformat() + "Z",
            "organizer": {"name": rep_name, "email": f"{rep_name.lower().replace(' ', '.')}@{DOMAIN}"},
            "attendees": [
                {"name": rep_name, "email": f"{rep_name.lower().replace(' ', '.')}@{DOMAIN}"},
                {"name": s.name, "email": s.email},
            ],
            "calendar_event_id": f"evt{rng.getrandbits(48):012x}",
            "meet_code": f"{rng.choice('abcdefghjk')}{rng.choice('mnpqrstuvw')}{rng.choice('xyzabc')}-"
                         f"{rng.getrandbits(16):04x}-{rng.choice('defghij')}{rng.choice('klmnop')}{rng.choice('qrstuv')}",
        }
        (REC / f"{title}.meta.json").write_text(json.dumps(meta, indent=2))
        if not s.audio_only:
            (REC / f"{title} - Transcript.txt").write_text(transcript_text(title, s, start, dialogue), encoding="utf-8")
        if s.audio_only or args.audio == "all":
            if args.audio != "none":
                voice = PROSPECT_VOICES[s.gender][i % 3]
                audio_jobs.append((dialogue, REPS[s.rep][1], voice, REC / f"{title}.mp3"))

        if s.payment:
            p = s.payment
            payments.append({
                "Customer Name": p.get("name", s.name),
                "Email": p.get("email", s.email),
                "Amount": p["amount"],
                "Product": p["product"],
                "Payment Date": p["date"],
                "Status": p.get("status", "Paid"),
            })
            if p["product"].endswith("(1 of 3)"):  # second instalment for the early payment-plan buyers
                second = datetime.fromisoformat(p["date"]) + timedelta(days=30)
                if second <= datetime(2026, 12, 10):
                    payments.append({**payments[-1], "Product": p["product"].replace("1 of 3", "2 of 3"),
                                     "Payment Date": second.date().isoformat()})

    for p in EXTRA_PAYMENTS:
        payments.append({"Customer Name": p["name"], "Email": p["email"], "Amount": p["amount"],
                         "Product": p["product"], "Payment Date": p["date"], "Status": "Paid"})
    payments.sort(key=lambda r: r["Payment Date"])

    cols = ["Customer Name", "Email", "Amount", "Product", "Payment Date", "Status"]
    with open(OUT / "airtable_payments.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(payments)
    with open(OUT / "demo_new_payment.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerow({"Customer Name": DEMO_PAYMENT["name"], "Email": DEMO_PAYMENT["email"],
                    "Amount": DEMO_PAYMENT["amount"], "Product": DEMO_PAYMENT["product"],
                    "Payment Date": DEMO_PAYMENT["date"], "Status": "Paid"})

    if audio_jobs:
        print(f"Generating {len(audio_jobs)} recordings with edge-tts ...")
        for dialogue, rv, pv, path in audio_jobs:
            asyncio.run(tts(dialogue, rv, pv, path))
            print(f"  {path.name} ({path.stat().st_size / 1e6:.1f} MB)")

    print(f"Wrote {len(CALLS)} calls to {REC}")
    print(f"Wrote {len(payments)} payments to {OUT / 'airtable_payments.csv'}")


if __name__ == "__main__":
    main()
